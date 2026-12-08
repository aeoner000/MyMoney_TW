"""同步流程測試：多來源、錯誤隔離、報價沿用、歷史節流、對帳。"""

from datetime import date, datetime, timedelta
from decimal import Decimal

from mymoney.brokers.mock import MockBroker
from mymoney.config import Settings
from mymoney.models import CashFlow, CashFlowKind, HistoryEvent, HistoryKind, Quote, Side, Trade
from mymoney.quotes.mock import MockQuotes
from mymoney.service import Tracker
from mymoney.storage import Storage

NOW = datetime(2026, 12, 7, 13, 30)


class Clock:
    def __init__(self, t: datetime) -> None:
        self.t = t

    def __call__(self) -> datetime:
        return self.t


class FailingSource:
    name = "broken"

    def fetch_new_trades(self):
        raise ConnectionError("連線逾時")


class FlakyQuotes:
    name = "flaky"

    def __init__(self) -> None:
        self.fail = False

    def fetch_quotes(self, symbols):
        if self.fail:
            raise ConnectionError("網路中斷")
        return {s: Quote(s, Decimal("123"), NOW) for s in symbols}


def _storage():
    st = Storage(":memory:")
    st.add_cash_flow(CashFlow("f1", CashFlowKind.DEPOSIT, Decimal("2000000"), NOW.replace(hour=8)))
    return st


def test_refresh_with_mock_twice_is_idempotent():
    clock = Clock(NOW)
    st = _storage()
    tracker = Tracker(st, [MockBroker(clock=clock)], MockQuotes(clock=clock), clock=clock)

    r = tracker.refresh()
    assert len(r.new_trades) == 3
    assert {p.symbol: p.quantity for p in r.snapshot.positions} == {"2330": 1000, "2317": 1000}
    assert all(p.market_price is not None for p in r.snapshot.positions)
    assert r.holdings_diffs == []
    assert r.holdings_checked_at == NOW

    clock.t = NOW + timedelta(seconds=10)
    r2 = tracker.refresh()
    assert r2.new_trades == []
    assert len(st.equity_history()) == 1  # 60 秒內不重複記錄

    clock.t = NOW + timedelta(seconds=70)
    tracker.refresh()
    assert len(st.equity_history()) == 2


def test_one_failing_source_does_not_stop_others():
    clock = Clock(NOW)
    tracker = Tracker(_storage(), [FailingSource(), MockBroker(clock=clock)], MockQuotes(clock=clock), clock=clock)
    r = tracker.refresh()
    assert len(r.new_trades) == 3
    assert any("broken" in w and "連線逾時" in w for w in r.warnings)
    assert r.snapshot is not None


def test_quote_failure_keeps_last_quotes():
    clock = Clock(NOW)
    quotes = FlakyQuotes()
    tracker = Tracker(_storage(), [MockBroker(clock=clock)], quotes, clock=clock)
    tracker.refresh()
    quotes.fail = True
    clock.t = NOW + timedelta(seconds=5)
    r = tracker.refresh()
    assert any("報價更新失敗" in w for w in r.warnings)
    assert set(r.stale_quotes) == {"2330", "2317"}
    assert all(p.market_price == Decimal("123") for p in r.snapshot.positions)


def test_ledger_error_is_reported_not_raised():
    st = _storage()
    st.add_trades(
        [Trade("other", "manual-1", "2330", Side.SELL, 1000, Decimal(1), Decimal(0), Decimal(0), NOW.replace(hour=9))],
        NOW,
    )
    r = Tracker(st, [], MockQuotes(), clock=Clock(NOW)).refresh()
    assert r.snapshot is None
    assert "期初持股" in r.ledger_error


def test_holdings_mismatch_is_reported():
    class Broker(MockBroker):
        def fetch_holdings(self):
            return {"2330": 2000, "2317": 1000}

    clock = Clock(NOW)
    r = Tracker(_storage(), [Broker(clock=clock)], MockQuotes(clock=clock), clock=clock).refresh()
    assert [(d.symbol, d.ledger_qty, d.broker_qty) for d in r.holdings_diffs] == [("2330", 1000, 2000)]


def test_from_settings_skips_unconfigured_broker(tmp_path):
    settings = Settings(db_path=tmp_path / "x.db", brokers=("mock", "kgi"), quote_source="mock")
    tracker = Tracker.from_settings(settings, Storage(settings.db_path))
    assert [s.name for s in tracker.sources] == ["mock"]
    assert any("kgi" in w and "KGI_PERSON_ID" in w for w in tracker.startup_warnings)


def test_monthly_rebate_posted_on_pay_day_and_recalculated():
    from mymoney.fees import FeeSchedule
    from mymoney.models import CashFlowKind

    st = _storage()

    def add(tid, fee, at):
        st.add_trades([Trade("taishin", tid, "2330", Side.BUY, 1000, Decimal("100"), Decimal(fee), Decimal(0), at)], at)

    add("a", "1425", datetime(2026, 11, 20, 10))
    monthly = FeeSchedule(discount=Decimal("0.3"), monthly_rebate=True)
    clock = Clock(datetime(2026, 12, 9, 23, 59))
    tracker = Tracker(
        st, [], FlakyQuotes(), clock=clock, fees_for=lambda b: monthly if b == "taishin" else FeeSchedule()
    )

    r = tracker.refresh()  # 退回日前：只顯示待退
    assert [(p.month, p.amount) for p in r.pending_rebates] == [("2026-11", Decimal("997"))]
    assert not [f for f in st.list_cash_flows() if f.kind is CashFlowKind.FEE_REBATE]
    before = r.snapshot
    assert before.rebate_receivable == Decimal("997")  # 算進本金價值
    assert before.total_equity == before.cash + before.market_value + Decimal("997")  # 但不算進剩餘資金

    clock.t = datetime(2026, 12, 10, 9, 0)
    r = tracker.refresh()  # 退回日：自動加回剩餘資金
    rebates = [f for f in st.list_cash_flows() if f.kind is CashFlowKind.FEE_REBATE]
    assert [(f.amount, f.occurred_at) for f in rebates] == [(Decimal("997"), datetime(2026, 12, 10))]
    assert r.snapshot.fee_rebates == Decimal("997")
    assert r.snapshot.rebate_receivable == 0
    assert r.snapshot.cash == before.cash + Decimal("997")  # 退回日轉成剩餘資金
    assert r.snapshot.total_equity == before.total_equity  # 本金價值不跳動
    assert r.pending_rebates == []

    tracker.refresh()  # 重複同步不會重複退
    assert len([f for f in st.list_cash_flows() if f.kind is CashFlowKind.FEE_REBATE]) == 1

    add("manual-b", "20", datetime(2026, 11, 25, 10))  # 事後補記 11 月成交 → 退佣跟著重算
    tracker.refresh()
    rebates = [f for f in st.list_cash_flows() if f.kind is CashFlowKind.FEE_REBATE]
    assert [f.amount for f in rebates] == [Decimal("1011")]

    st.delete_manual_trade("taishin", "manual-b")
    tracker.refresh()
    assert [f.amount for f in st.list_cash_flows() if f.kind is CashFlowKind.FEE_REBATE] == [Decimal("997")]


def test_history_import_sets_lifetime_deposit_and_full_daily_series():
    st = _storage()  # 期初本金 2,000,000 記在 NOW 08:00
    tracker = Tracker(st, [], MockQuotes(), clock=Clock(NOW))
    tracker.refresh()
    events = [
        HistoryEvent(date(2024, 5, 2), HistoryKind.DEPOSIT, Decimal("1500000")),
        HistoryEvent(date(2025, 8, 1), HistoryKind.REALIZED, Decimal("480000")),
        HistoryEvent(date(2026, 12, 7), HistoryKind.REALIZED, Decimal("1")),  # 開始記帳當天：不使用
    ]
    plan = tracker.plan_history_import(events)
    assert plan.late_events == 1
    assert plan.net_deposit == Decimal("1500000")
    assert plan.cost_value == Decimal("1980000")
    assert plan.prestart_gain == Decimal("500000")
    tracker.apply_history_import(plan)

    r = tracker.refresh()
    s = r.snapshot
    assert s.net_deposit == Decimal("1500000")
    assert s.cash == Decimal("2000000")  # 剩餘資金不變
    assert s.total_return == Decimal("500000")
    rows = tracker.full_daily()
    assert [row[0] for row in rows[:2]] == [date(2024, 5, 2), date(2025, 8, 1)]
    assert rows[-1][0] == NOW.date() and rows[-1][1] == Decimal("1500000")  # 已存的走勢也改成新投入成本
    years = {y.year: y.gain for y in tracker.yearly_gains(s)}
    assert years == {2024: Decimal(0), 2025: Decimal("480000"), 2026: Decimal("20000")}
    assert sum(years.values()) == s.total_return


class FakeCloses:
    """假的歷史收盤價：0050 當交易日曆（12/03 休市），2330 有收盤價。"""

    name = "fake_closes"

    def __init__(self, through: date = date(2026, 12, 8)) -> None:
        self.through = through
        self.calls: list[tuple[str, int, int]] = []
        self.fail = False
        days = [date(2026, 12, d) for d in (1, 2, 4, 7, 8)]
        self.data = {
            "0050": dict.fromkeys(days, Decimal("200")),
            "2330": {
                date(2026, 12, 1): Decimal("1000"),
                date(2026, 12, 2): Decimal("1010"),
                date(2026, 12, 4): Decimal("1020"),
                date(2026, 12, 7): Decimal("990"),  # 12/08 沒成交：沿用 12/07
            },
        }

    def fetch_month(self, symbol, year, month):
        self.calls.append((symbol, year, month))
        if self.fail:
            raise ConnectionError("證交所逾時")
        return {d: p for d, p in self.data.get(symbol, {}).items() if d <= self.through}


def test_backfill_closes_fills_trading_days_without_after_close_record():
    closes = FakeCloses()
    clock = Clock(datetime(2026, 12, 1, 20, 0))
    st = Storage(":memory:")
    st.add_cash_flow(CashFlow("f1", CashFlowKind.DEPOSIT, Decimal("1000000"), datetime(2026, 12, 1, 8)))
    buy = Trade("x", "b1", "2330", Side.BUY, 1000, Decimal("900"), Decimal(0), Decimal(0), datetime(2026, 12, 1, 10))
    st.add_trades([buy], datetime(2026, 12, 1, 10))
    tracker = Tracker(st, [], FlakyQuotes(), clock=clock, close_source=closes)
    tracker.refresh(force=True)  # 12/01 20:00 即時紀錄
    clock.t = datetime(2026, 12, 2, 10, 0)
    tracker.refresh(force=True)  # 12/02 只有盤中紀錄
    clock.t = datetime(2026, 12, 9, 14, 0)
    r = tracker.refresh(force=True)

    assert r.closes_filled == [date(2026, 12, 2), date(2026, 12, 4), date(2026, 12, 7), date(2026, 12, 8)]
    daily = {d: eq for d, _dep, _c, _m, eq in st.daily_equity()}
    assert daily[date(2026, 12, 4)] == Decimal("100000") + 1000 * Decimal("1020")
    assert daily[date(2026, 12, 8)] == Decimal("100000") + 1000 * Decimal("990")  # 沒成交沿用前一天
    assert date(2026, 12, 3) not in daily  # 休市日不補
    est = [t for t, src in st.snapshot_sources().items() if src == "close_est"]
    assert sorted(t.date() for t in est) == r.closes_filled
    assert all(t.hour == 13 and t.minute == 30 for t in est)
    assert st.closes_checked_through() == date(2026, 12, 8)

    calls = len(closes.calls)
    clock.t = datetime(2026, 12, 9, 15, 0)
    assert tracker.refresh(force=True).closes_filled == []
    assert len(closes.calls) == calls  # 處理過的日子不再查


def test_backfill_closes_waits_for_unpublished_day_and_retries_after_failure():
    closes = FakeCloses(through=date(2026, 12, 7))  # 12/08 的收盤資料還沒公布
    clock = Clock(datetime(2026, 12, 4, 20, 0))
    st = Storage(":memory:")
    st.add_cash_flow(CashFlow("f1", CashFlowKind.DEPOSIT, Decimal("1000"), datetime(2026, 12, 4, 8)))
    tracker = Tracker(st, [], FlakyQuotes(), clock=clock, close_source=closes)
    tracker.refresh(force=True)

    closes.fail = True
    clock.t = datetime(2026, 12, 9, 14, 0)
    r = tracker.refresh(force=True)
    assert r.closes_filled == [] and any("歷史收盤價" in w for w in r.warnings)
    assert st.closes_checked_through() is None

    closes.fail = False
    clock.t = datetime(2026, 12, 9, 15, 0)
    assert tracker.refresh(force=True).closes_filled == [date(2026, 12, 7)]
    assert st.closes_checked_through() == date(2026, 12, 7)  # 12/08 不能當成休市，之後再補

    closes.through = date(2026, 12, 8)
    clock.t = datetime(2026, 12, 9, 16, 0)
    assert tracker.refresh(force=True).closes_filled == [date(2026, 12, 8)]
