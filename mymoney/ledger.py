"""帳本計算：由入金、成交與報價確定性地算出現金、持股與損益（平均成本法）。"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal

from mymoney.models import CashFlow, PortfolioSnapshot, Position, Quote, Side, Trade


class LedgerError(ValueError):
    """帳務資料不合理，例如賣出股數超過持有。"""


@dataclass(slots=True)
class _Holding:
    quantity: int = 0
    total_cost: Decimal = Decimal(0)


def build_snapshot(
    cash_flows: Iterable[CashFlow],
    trades: Iterable[Trade],
    quotes: Mapping[str, Quote],
    as_of: datetime,
) -> PortfolioSnapshot:
    """只使用 as_of 當下或之前發生的入金與成交，避免用未來資料。"""
    net_deposit = sum(
        (f.signed_amount for f in cash_flows if f.occurred_at <= as_of), Decimal(0)
    )
    cash = net_deposit
    realized = Decimal(0)
    holdings: dict[str, _Holding] = {}

    ordered = sorted(
        (t for t in trades if t.traded_at <= as_of),
        key=lambda t: (t.traded_at, t.broker, t.trade_id),
    )
    for t in ordered:
        if t.quantity <= 0:
            raise LedgerError(f"成交股數必須為正數：{t.broker}/{t.trade_id}")
        cash += t.cash_change
        h = holdings.setdefault(t.symbol, _Holding())
        if t.side is Side.BUY:
            h.quantity += t.quantity
            h.total_cost += t.gross_amount + t.fee + t.tax
        else:
            if t.quantity > h.quantity:
                raise LedgerError(
                    f"{t.symbol} 賣出 {t.quantity} 股超過持有 {h.quantity} 股（{t.broker}/{t.trade_id}）"
                )
            avg = h.total_cost / h.quantity
            cost_out = avg * t.quantity
            realized += t.cash_change - cost_out
            h.quantity -= t.quantity
            h.total_cost = Decimal(0) if h.quantity == 0 else h.total_cost - cost_out

    positions = tuple(
        Position(
            symbol=symbol,
            quantity=h.quantity,
            avg_cost=h.total_cost / h.quantity,
            market_price=_usable_price(quotes.get(symbol), as_of),
        )
        for symbol, h in sorted(holdings.items())
        if h.quantity > 0
    )
    return PortfolioSnapshot(
        as_of=as_of,
        net_deposit=net_deposit,
        cash=cash,
        positions=positions,
        realized_pnl=realized,
    )


def _usable_price(quote: Quote | None, as_of: datetime) -> Decimal | None:
    if quote is None or quote.quoted_at > as_of:
        return None
    return quote.price
