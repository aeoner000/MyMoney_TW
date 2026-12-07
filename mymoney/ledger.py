"""帳本計算：由本金異動、成交與報價，確定性地算出剩餘資金、持股與損益（平均成本法）。"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal

from mymoney.fees import FeeSchedule, rebate_amount, rebate_rate
from mymoney.models import AUTO_REBATE_PREFIX, CashFlow, CashFlowKind, PortfolioSnapshot, Position, Quote, Side, Trade


class LedgerError(ValueError):
    """帳務資料不合理，例如賣出股數超過持有。"""


@dataclass(slots=True)
class _Holding:
    quantity: int = 0
    total_cost: Decimal = Decimal(0)


def holdings_by_symbol(trades: Iterable[Trade], as_of: datetime | None = None) -> dict[str, int]:
    """只算股數（不檢查超賣），給對帳使用。"""
    out: dict[str, int] = {}
    for t in trades:
        if as_of is not None and t.traded_at > as_of:
            continue
        out[t.symbol] = out.get(t.symbol, 0) + (t.quantity if t.side is Side.BUY else -t.quantity)
    return {s: q for s, q in out.items() if q != 0}


def build_snapshot(
    cash_flows: Iterable[CashFlow],
    trades: Iterable[Trade],
    quotes: Mapping[str, Quote],
    as_of: datetime,
    rebate_receivable: Decimal = Decimal(0),
) -> PortfolioSnapshot:
    """只使用 as_of 當下或之前發生的資料，避免用未來資料算過去的值。

    rebate_receivable：還沒退回的手續費折讓，只加進本金價值，不加進剩餘資金。
    """
    flows = [f for f in cash_flows if f.occurred_at <= as_of]
    net_deposit = sum((f.deposit_change for f in flows), Decimal(0))
    cash = sum((f.cash_change for f in flows), Decimal(0))
    dividends = sum((f.amount for f in flows if f.kind is CashFlowKind.DIVIDEND), Decimal(0))
    rebates = sum((f.amount for f in flows if f.kind is CashFlowKind.FEE_REBATE), Decimal(0))
    realized = Decimal(0)
    holdings: dict[str, _Holding] = {}

    ordered = sorted(
        (t for t in trades if t.traded_at <= as_of),
        key=lambda t: (t.traded_at, t.side is Side.SELL, t.broker, t.trade_id),
    )
    for t in ordered:
        if t.quantity <= 0:
            raise LedgerError(f"成交股數必須為正數：{t.broker}/{t.trade_id}")
        cash += t.cash_change
        h = holdings.setdefault(t.symbol, _Holding())
        if t.side is Side.BUY:
            h.quantity += t.quantity
            h.total_cost += t.gross_amount + t.fee + t.tax
            continue
        if t.quantity > h.quantity:
            raise LedgerError(
                f"{t.symbol} 在 {t.traded_at:%Y-%m-%d %H:%M} 賣出 {t.quantity} 股，"
                f"但帳上只有 {h.quantity} 股（{t.broker}/{t.trade_id}）。"
                "如果是開始記帳前就持有的股票，請到「對帳」分頁從券商庫存匯入期初持股，或用「手動新增成交」補上。"
            )
        cost_out = h.total_cost * t.quantity / h.quantity
        realized += t.cash_change - cost_out
        h.quantity -= t.quantity
        h.total_cost = Decimal(0) if h.quantity == 0 else h.total_cost - cost_out

    positions = tuple(
        _position(symbol, h, quotes.get(symbol), as_of) for symbol, h in sorted(holdings.items()) if h.quantity > 0
    )
    return PortfolioSnapshot(
        as_of=as_of,
        net_deposit=net_deposit,
        cash=cash,
        positions=positions,
        realized_pnl=realized,
        dividend_income=dividends,
        fee_rebates=rebates,
        rebate_receivable=rebate_receivable,
    )


def _position(symbol: str, h: _Holding, quote: Quote | None, as_of: datetime) -> Position:
    usable = quote is not None and quote.quoted_at <= as_of
    return Position(
        symbol=symbol,
        quantity=h.quantity,
        avg_cost=h.total_cost / h.quantity,
        market_price=quote.price if usable else None,
        name=quote.name if quote is not None else "",
    )


@dataclass(frozen=True, slots=True)
class MonthlyRebate:
    broker: str
    month: str  # YYYY-MM：成交月份
    fee_total: Decimal  # 當月記錄的手續費合計
    rate: Decimal  # 退回比例
    amount: Decimal  # 退回金額
    pay_at: datetime  # 退回日：隔月 rebate_day 日 00:00

    @property
    def flow_id(self) -> str:
        return f"{AUTO_REBATE_PREFIX}{self.broker}-{self.month}"

    @property
    def note(self) -> str:
        return f"{self.month} 手續費 {self.fee_total:,.0f} × {self.rate} 自動折讓"


def monthly_rebates(
    trades: Iterable[Trade],
    fees_for: Callable[[str], FeeSchedule],
    prestart_fees: Mapping[tuple[str, str], Decimal] | None = None,
) -> list[MonthlyRebate]:
    """月退制券商：依成交月份加總記錄的手續費，算出隔月要退回的金額。

    prestart_fees：{(券商, "YYYY-MM"): 手續費}，開始記帳前已付、但折讓還沒退回的月份（從對帳單查得），
    一起算進該月的折讓。
    """
    totals: dict[tuple[str, int, int], Decimal] = {}
    for (broker, month), fee in (prestart_fees or {}).items():
        if fees_for(broker).monthly_rebate:
            key = (broker, int(month[:4]), int(month[5:7]))
            totals[key] = totals.get(key, Decimal(0)) + fee
    for t in trades:
        # 期初持股的手續費是開始記帳前就付的，不算進記帳後的月退
        if fees_for(t.broker).monthly_rebate and not t.is_opening:
            key = (t.broker, t.traded_at.year, t.traded_at.month)
            totals[key] = totals.get(key, Decimal(0)) + t.fee
    out: list[MonthlyRebate] = []
    for (broker, year, month), fee_total in sorted(totals.items()):
        s = fees_for(broker)
        next_year, next_month = (year + 1, 1) if month == 12 else (year, month + 1)
        out.append(
            MonthlyRebate(
                broker=broker,
                month=f"{year:04d}-{month:02d}",
                fee_total=fee_total,
                rate=rebate_rate(s),
                amount=rebate_amount(fee_total, s),
                pay_at=datetime(next_year, next_month, s.rebate_day),
            )
        )
    return out
