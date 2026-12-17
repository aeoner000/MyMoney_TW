"""帳本計算：由本金異動、成交與報價，確定性地算出剩餘資金、持股與損益（先進先出）。"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from decimal import Decimal

from mymoney.fees import FeeSchedule, rebate_amount, rebate_rate
from mymoney.models import (
    AUTO_REBATE_PREFIX,
    CashFlow,
    CashFlowKind,
    HistoryEvent,
    PortfolioSnapshot,
    Position,
    Quote,
    Side,
    Trade,
)


class LedgerError(ValueError):
    """帳務資料不合理，例如賣出股數超過持有。"""


@dataclass(slots=True)
class _Lot:
    """一筆買進還留在手上的部分。"""

    quantity: int
    cost: Decimal  # 含買進手續費
    buy_amount: Decimal  # 只有成交價金，用來算買進均價


@dataclass(slots=True)
class _Holding:
    """一檔股票的持有，按買進先後排成一批一批。"""

    lots: list[_Lot] = field(default_factory=list)

    @property
    def quantity(self) -> int:
        return sum(lot.quantity for lot in self.lots)

    @property
    def total_cost(self) -> Decimal:
        return sum((lot.cost for lot in self.lots), Decimal(0))

    @property
    def buy_amount(self) -> Decimal:
        return sum((lot.buy_amount for lot in self.lots), Decimal(0))

    def take(self, qty: int) -> Decimal:
        """先進先出取出 qty 股（從最早買進的那批扣起），回傳取出部分的持有成本（含買進手續費）。"""
        cost = Decimal(0)
        while qty > 0:
            lot = self.lots[0]
            if qty >= lot.quantity:
                cost += lot.cost
                qty -= lot.quantity
                self.lots.pop(0)
                continue
            part = lot.cost * qty / lot.quantity
            lot.buy_amount -= lot.buy_amount * qty / lot.quantity
            lot.cost -= part
            lot.quantity -= qty
            cost += part
            qty = 0
        return cost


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
    prestart = sum((f.amount for f in flows if f.kind is CashFlowKind.PRESTART_GAIN), Decimal(0))
    kept = [t for t in trades if t.traded_at <= as_of]
    cash += sum((t.cash_change for t in kept), Decimal(0))
    holdings, sales = _replay(kept)
    realized = sum((s.pnl for s in sales.values()), Decimal(0))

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
        prestart_gain=prestart,
    )


@dataclass(frozen=True, slots=True)
class Sale:
    """一筆賣出的已實現損益（先進先出；已扣買進與賣出的手續費、交易稅）。"""

    cost: Decimal  # 賣出部分的持有成本（含買進手續費）
    pnl: Decimal  # 賣出淨收入 − 持有成本

    @property
    def pnl_pct(self) -> Decimal | None:
        return self.pnl / self.cost * 100 if self.cost else None


def _replay(trades: Iterable[Trade]) -> tuple[dict[str, _Holding], dict[tuple[str, str], Sale]]:
    """依日期重算持股，回傳（各股持有狀態, 每筆賣出的損益 {(券商, 成交序號): Sale}）。

    跟券商 App 一樣先進先出：賣出從最早買進的那批扣起，扣到的成本算已實現；後來買的留在庫存，
    以它自己的買進成本算未實現。即時成交與對帳單都沒有可靠的逐筆時間，所以同一天的買進
    先排進庫存（排在之前的庫存後面）再處理當天的賣出，當天先賣後買也不會誤判超賣。
    """
    holdings: dict[str, _Holding] = {}
    sales: dict[tuple[str, str], Sale] = {}
    days: dict[tuple[date, str], list[Trade]] = {}
    for t in sorted(trades, key=lambda t: (t.traded_at, t.broker, t.trade_id)):
        if t.quantity <= 0:
            raise LedgerError(f"成交股數必須為正數：{t.broker}/{t.trade_id}")
        days.setdefault((t.traded_at.date(), t.symbol), []).append(t)
    for (_day, symbol), group in sorted(days.items(), key=lambda kv: kv[0]):
        h = holdings.setdefault(symbol, _Holding())
        h.lots += [
            _Lot(t.quantity, t.gross_amount + t.fee + t.tax, t.gross_amount) for t in group if t.side is Side.BUY
        ]
        for t in group:
            if t.side is Side.BUY:
                continue
            if t.quantity > h.quantity:
                raise LedgerError(
                    f"{t.symbol} 在 {t.traded_at:%Y-%m-%d %H:%M} 賣出 {t.quantity} 股，"
                    f"但帳上只有 {h.quantity} 股（{t.broker}/{t.trade_id}）。"
                    "如果是開始記帳前就持有的股票，請到「對帳」分頁從券商庫存匯入期初持股，或用「手動新增成交」補上。"
                )
            cost_out = h.take(t.quantity)
            sales[(t.broker, t.trade_id)] = Sale(cost_out, t.cash_change - cost_out)
    return holdings, sales


def realized_by_trade(trades: Iterable[Trade]) -> dict[tuple[str, str], Sale]:
    """每筆賣出的已實現損益，算法與 build_snapshot 的已實現損益相同（各筆加總＝已實現損益）。"""
    return _replay(trades)[1]


def _position(symbol: str, h: _Holding, quote: Quote | None, as_of: datetime) -> Position:
    usable = quote is not None and quote.quoted_at <= as_of
    return Position(
        symbol=symbol,
        quantity=h.quantity,
        avg_cost=h.total_cost / h.quantity,
        buy_price=h.buy_amount / h.quantity,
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


def rebate_receivable_at(
    trades: Iterable[Trade],
    at: datetime,
    fees_for: Callable[[str], FeeSchedule],
    prestart_fees: Mapping[tuple[str, str], Decimal] | None = None,
) -> Decimal:
    """at 那一刻還沒到退回日的月退折讓合計（只用 at 當下或之前的成交）。"""
    rebates = monthly_rebates((t for t in trades if t.traded_at <= at), fees_for, prestart_fees)
    return sum((r.amount for r in rebates if r.pay_at > at), Decimal(0))


MARKET_CLOSE = time(13, 30)  # 收盤時間：這之後的紀錄才算當天收盤總價值


def close_gap_days(record_times: Iterable[datetime], start: date, end: date) -> list[date]:
    """start～end（含）的平日裡，沒有收盤後（13:30 以後）紀錄的日子；休市日由呼叫端再用交易日曆排除。"""
    closed = {t.date() for t in record_times if t.time() >= MARKET_CLOSE}
    days = (start + timedelta(days=i) for i in range((end - start).days + 1))
    return [d for d in days if d.weekday() < 5 and d not in closed]


def close_on(closes: Mapping[date, Decimal], day: date) -> Decimal | None:
    """day 當天的收盤價；當天沒有成交（暫停交易、冷門股）時沿用之前最近一天的收盤價。"""
    earlier = [d for d in closes if d <= day]
    return closes[max(earlier)] if earlier else None


def period_gain(
    start_equity: Decimal, start_deposit: Decimal, end_equity: Decimal, end_deposit: Decimal
) -> tuple[Decimal, Decimal | None]:
    """期間損益：總價值變動扣掉期間的本金進出。

    報酬率用簡單 Dietz 法：損益 ÷（期初總價值 + 期間本金淨投入的一半），期間中途大筆入金時不會被高估；
    分母不大於 0 時不算報酬率。
    """
    flow = end_deposit - start_deposit
    gain = (end_equity - start_equity) - flow
    base = start_equity + flow / 2
    return gain, (gain / base * 100 if base > 0 else None)


def change_since_previous_day(
    daily: Iterable[tuple[date, Decimal, Decimal, Decimal, Decimal]],
    today: date,
    equity: Decimal,
    deposit: Decimal,
) -> tuple[Decimal, Decimal | None] | None:
    """今日損益：以今天之前最後一個有紀錄日（每日最後一筆）為基準；沒有更早的紀錄時回傳 None。

    daily：storage.daily_equity() 的（日期, 本金, 剩餘資金, 持股市值, 總價值），今天以後的紀錄不使用。
    """
    base: tuple[Decimal, Decimal] | None = None
    for day, dep, _cash, _mv, eq in sorted(daily, key=lambda row: row[0]):
        if day < today:
            base = (eq, dep)
    if base is None:
        return None
    return period_gain(base[0], base[1], equity, deposit)


def rebate_for_month(rebates: Iterable[MonthlyRebate], as_of: datetime) -> Decimal:
    """as_of 所在月份的成交產生、還沒退回的手續費折讓合計（月退制）。"""
    month = f"{as_of:%Y-%m}"
    return sum((r.amount for r in rebates if r.month == month), Decimal(0))


# ---- 歷年走勢與各年度損益 ----
DailyRow = tuple[date, Decimal, Decimal | None, Decimal | None, Decimal]  # 日期, 本金, 剩餘資金, 持股市值, 總價值


def history_points(events: Iterable[HistoryEvent]) -> list[tuple[date, Decimal, Decimal]]:
    """記帳前每個有事件的日子收盤後的（日期, 累計投入本金, 成本口徑總價值）。"""
    by_day: dict[date, tuple[Decimal, Decimal]] = {}
    for e in events:
        dep, eq = by_day.get(e.day, (Decimal(0), Decimal(0)))
        by_day[e.day] = (dep + e.deposit_change, eq + e.equity_change)
    out: list[tuple[date, Decimal, Decimal]] = []
    dep_total = eq_total = Decimal(0)
    for day in sorted(by_day):
        dep_total += by_day[day][0]
        eq_total += by_day[day][1]
        out.append((day, dep_total, eq_total))
    return out


def merge_history(
    history: Iterable[tuple[date, Decimal, Decimal]], daily: Iterable[DailyRow], start: date | None
) -> list[DailyRow]:
    """把記帳前的歷年走勢接在記帳後的每日紀錄前面。

    start：開始記帳的日子；記帳前的點只取 start 之前，避免和記帳後的紀錄重疊。
    記帳前沒有剩餘資金、持股市值的拆分，這兩欄是 None。
    """
    rows = list(daily)
    cut = start or (rows[0][0] if rows else None)
    early: list[DailyRow] = [(d, dep, None, None, eq) for d, dep, eq in history if cut is None or d < cut]
    return early + rows


Point = tuple[date, Decimal, Decimal]  # 日期, 本金, 總價值


def weighted_gain(start: Point, points: Iterable[Point], end: Point) -> tuple[Decimal, Decimal | None]:
    """期間損益與報酬率（修正 Dietz 法：以期間平均投入的資金為分母）。

    損益 =（期末總價值 − 期初總價值）−（期末本金 − 期初本金）
    平均資金 = 期初總價值 + Σ 每筆本金進出 × 該筆之後剩下的天數 ÷ 期間天數
    例：年初 100 萬，7/1 再投入 100 萬 → 上半年以 100 萬、下半年以 200 萬計，平均約 150 萬。
    期初總價值為 0（第一次入金的那一期）時，期間從第一筆入金那天算起，等於以入金當下的本金計。
    本金進出的日期取自走勢中本金有變動的那一天（points 是期間內的點，期初點本身不要再放進來）；
    平均資金不大於 0 時不算報酬率。
    """
    s_day, s_dep, s_eq = start
    e_day, e_dep, e_eq = end
    seq = sorted((p for p in points if s_day <= p[0] <= e_day), key=lambda p: p[0])
    flows: list[tuple[date, Decimal]] = []
    prev = s_dep
    for day, dep, _eq in [*seq, end]:
        if dep != prev:
            flows.append((day, dep - prev))
            prev = dep
    gain = (e_eq - s_eq) - (e_dep - s_dep)
    if s_eq == 0 and flows:
        s_day = flows[0][0]
    span = (e_day - s_day).days
    base = s_eq + sum(
        (f * (Decimal((e_day - d).days) / span if span > 0 else Decimal(1)) for d, f in flows), Decimal(0)
    )
    return gain, (gain / base * 100 if base > 0 else None)


@dataclass(frozen=True, slots=True)
class YearGain:
    year: int
    gain: Decimal  # 年底（今年用現在）總價值 − 年初總價值 − 當年本金淨投入
    pct: Decimal | None  # 修正 Dietz 報酬率（以當年平均投入資金為分母，見 weighted_gain）
    start_equity: Decimal
    end_equity: Decimal
    net_flow: Decimal  # 當年本金淨投入（投入 − 提出）


@dataclass(frozen=True, slots=True)
class MonthGain:
    year: int
    month: int
    gain: Decimal  # 月底（本月用現在）總價值 − 月初總價值 − 當月本金淨投入
    pct: Decimal | None  # 修正 Dietz 報酬率（以當月平均投入資金為分母）
    start_equity: Decimal
    end_equity: Decimal
    net_flow: Decimal  # 當月本金淨投入（投入 − 提出）


def _points_until(rows: Iterable[DailyRow], today: date, equity: Decimal, deposit: Decimal) -> list[Point]:
    """今天以前的每日點（依日期排序），最後接上今天現在的值；今天以後的紀錄不使用。"""
    points = [(d, dep, eq) for d, dep, _c, _m, eq in sorted(rows, key=lambda r: r[0]) if d < today]
    points.append((today, deposit, equity))
    return points


def _gain_between(
    points: list[Point], first: date, last: date
) -> tuple[Decimal, Decimal | None, Decimal, Decimal, Decimal]:
    """first～last（含）這段的（損益, 報酬率, 期初總價值, 期末總價值, 本金淨投入）。

    期初＝first 之前最後一個點（之前沒有點就從 0 開始），期末＝期間內最後一個點（沒有就沿用期初）。
    相鄰期間首尾相接，所以各段損益加總等於整段損益。
    """
    before = [p for p in points if p[0] < first]
    inside = [p for p in points if first <= p[0] <= last]
    s_dep, s_eq = (before[-1][1], before[-1][2]) if before else (Decimal(0), Decimal(0))
    end = inside[-1] if inside else (last, s_dep, s_eq)
    gain, pct = weighted_gain((first, s_dep, s_eq), inside, (last, end[1], end[2]))
    return gain, pct, s_eq, end[2], end[1] - s_dep


def yearly_gains(rows: Iterable[DailyRow], today: date, equity: Decimal, deposit: Decimal) -> list[YearGain]:
    """各年度損益（新到舊）。rows 是 merge_history 的結果；今天以後的紀錄不使用，今天以現在的值計。

    年初＝前一年最後一個點（第一年從 0 開始），年底＝當年最後一個點（今年用現在）。
    各年度損益加總等於總報酬（總價值 − 本金），因為起點是 0。
    """
    points = _points_until(rows, today, equity, deposit)
    out: list[YearGain] = []
    for year in range(points[0][0].year, today.year + 1):
        end_day = today if year == today.year else date(year, 12, 31)
        out.append(YearGain(year, *_gain_between(points, date(year, 1, 1), end_day)))
    return out[::-1]


def monthly_gains(
    rows: Iterable[DailyRow], year: int, today: date, equity: Decimal, deposit: Decimal
) -> list[MonthGain]:
    """year 年各月損益（新到舊），算法與 yearly_gains 相同，所以當年各月加總等於該年度損益。

    只列第一個點所在月份之後、今天所在月份（含）之前的月份；year 不在這範圍時回傳空清單。
    """
    points = _points_until(rows, today, equity, deposit)
    first = points[0][0]
    out: list[MonthGain] = []
    for month in range(1, 13):
        start = date(year, month, 1)
        if (year, month) < (first.year, first.month) or start > today:
            continue
        next_start = date(year + 1, 1, 1) if month == 12 else date(year, month + 1, 1)
        end_day = min(today, next_start - timedelta(days=1))
        out.append(MonthGain(year, month, *_gain_between(points, start, end_day)))
    return out[::-1]


def prestart_gain_amount(flows: Iterable[CashFlow], history_net_deposit: Decimal) -> tuple[datetime, Decimal] | None:
    """記帳前累計損益：期初本金（開始記帳那一刻的投入本金與期初持股成本）減去歷年實際投入的本金。

    回傳（開始記帳的時間, 金額）；沒有任何本金紀錄時回傳 None。
    """
    base = [f for f in flows if f.kind is not CashFlowKind.PRESTART_GAIN]
    if not base:
        return None
    start = min(f.occurred_at for f in base)
    opening = sum((f.deposit_change for f in base if f.occurred_at == start), Decimal(0))
    return start, opening - history_net_deposit
