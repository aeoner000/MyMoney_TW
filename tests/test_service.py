"""同步流程測試：多來源、錯誤隔離、報價沿用、歷史節流、對帳。"""

import threading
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


def test_quote_source_warnings_are_shown():
    clock = Clock(NOW)
    quotes = FlakyQuotes()
    quotes.warnings = ["台新報價失敗，改用證交所：逾時"]
    r = Tracker(_storage(), [MockBroker(clock=clock)], quotes, clock=clock).refresh()
    assert "台新報價失敗，改用證交所：逾時" in r.warnings


def test_from_settings_taishin_quotes_use_current_login(tmp_path):
    from mymoney.quotes.broker import BrokerQuotes

    settings = Settings(db_path=tmp_path / "x.db", brokers=("mock",), quote_source="taishin")
    tracker = Tracker.from_settings(settings, Storage(settings.db_path))
    assert isinstance(tracker.quote_source, BrokerQuotes)
    assert tracker.close_source is not None
    assert tracker.quote_source._find_broker("mock") is tracker.sources[0]
    assert tracker.quote_source._find_broker("taishin") is None
    renewed = MockBroker()
    tracker.sources = [renewed]  # 重新登入後換成新的連線
    assert tracker.quote_source._find_broker("mock") is renewed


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


def test_backfilled_close_includes_rebate_paid_in_the_gap():
    """沒開程式的期間跨過折讓退回日：補的收盤總價值要含已退回的折讓。"""
    from mymoney.fees import FeeSchedule

    closes = FakeCloses(through=date(2026, 12, 11))
    closes.data = {
        "0050": dict.fromkeys([date(2026, 12, d) for d in (9, 10, 11)], Decimal("200")),
        "2330": dict.fromkeys([date(2026, 12, d) for d in (9, 10, 11)], Decimal("100")),
    }
    clock = Clock(datetime(2026, 12, 9, 20, 0))
    st = Storage(":memory:")
    st.add_cash_flow(CashFlow("f1", CashFlowKind.DEPOSIT, Decimal("201425"), datetime(2026, 11, 1, 8)))
    at = datetime(2026, 11, 20, 10)
    st.add_trades([Trade("taishin", "a", "2330", Side.BUY, 1000, Decimal("100"), Decimal("1425"), Decimal(0), at)], at)
    monthly = FeeSchedule(discount=Decimal("0.3"), monthly_rebate=True)
    tracker = Tracker(st, [], FlakyQuotes(), clock=clock, close_source=closes, fees_for=lambda _b: monthly)
    tracker.refresh(force=True)
    clock.t = datetime(2026, 12, 12, 14, 0)
    assert date(2026, 12, 11) in tracker.refresh(force=True).closes_filled
    daily = {d: eq for d, _dep, _c, _m, eq in st.daily_equity()}
    assert daily[date(2026, 12, 11)] == Decimal("100000") + Decimal("100000") + Decimal("997")


# ---- 背景同步：查券商時畫面不用等 ----
class GatedBroker(MockBroker):
    """等 gate 打開才回傳成交，用來模擬很慢的券商。"""

    def __init__(self, clock) -> None:
        super().__init__(clock=clock)
        self.gate = threading.Event()
        self.started = threading.Event()
        self.calls = 0

    def fetch_new_trades(self):
        self.calls += 1
        self.started.set()
        assert self.gate.wait(10)
        return super().fetch_new_trades()

    def fetch_holdings(self):
        return None  # 不提供庫存；原本的實作會再呼叫一次 fetch_new_trades，影響計數


def _wait(tracker):
    tracker._thread.join(10)
    assert not tracker.syncing


def test_view_works_while_background_sync_is_running_and_saves_nothing():
    clock = Clock(NOW)
    st = _storage()
    buy = Trade("x", "b1", "2454", Side.BUY, 1000, Decimal("900"), Decimal(0), Decimal(0), NOW.replace(hour=9))
    st.add_trades([buy], NOW)
    broker = GatedBroker(clock)
    tracker = Tracker(st, [broker], FlakyQuotes(), clock=clock, sync_seconds=3600)

    assert tracker.start_sync()
    assert broker.started.wait(10) and tracker.syncing
    assert not tracker.start_sync(force=True)  # 已經在同步：不會再開一個
    r = tracker.view()
    assert r.last_sync_at is None and not r.synced
    assert r.snapshot.market_value == Decimal("900000")  # 還沒有報價，先用成本
    assert st.equity_history() == []  # 成本估的總價值不能寫進走勢

    broker.gate.set()
    _wait(tracker)
    assert broker.calls == 1
    r = tracker.view()
    assert r.last_sync_at == NOW and {p.symbol for p in r.snapshot.positions} == {"2330", "2317", "2454"}
    assert all(p.market_price is not None for p in r.snapshot.positions)
    assert len(st.equity_history()) == 1
    assert not tracker.start_sync()  # 還沒到下次查詢時間
    assert tracker.start_sync(force=True)  # 立即更新
    _wait(tracker)
    assert broker.calls == 2


def test_lazy_tracker_connects_on_first_sync_and_view_keeps_warnings(tmp_path):
    settings = Settings(db_path=tmp_path / "x.db", brokers=("mock", "kgi"), quote_source="mock")
    tracker = Tracker.from_settings(settings, Storage(settings.db_path), lazy=True)
    assert tracker.sources == [] and tracker.startup_warnings == []  # 還沒登入
    tracker.start_sync()
    _wait(tracker)
    assert [s.name for s in tracker.sources] == ["mock"]
    for _ in range(2):  # 警告留到下次同步，不會因為重畫就消失
        assert any("kgi" in w for w in tracker.view().warnings)


def test_background_sync_crash_becomes_warning_and_waits_for_next_interval(monkeypatch):
    clock = Clock(NOW)
    tracker = Tracker(_storage(), [], MockQuotes(clock=clock), clock=clock, sync_seconds=3600)

    def crash(*_args):
        raise RuntimeError("壞掉了")

    with monkeypatch.context() as m:
        m.setattr(tracker, "_finalize_history", crash)
        tracker.start_sync()
        _wait(tracker)
    r = tracker.view()
    assert any("同步失敗" in w and "壞掉了" in w for w in r.warnings) and r.last_sync_at is None
    assert not tracker.start_sync()  # 不會一直重試
    clock.t = NOW + timedelta(hours=1)
    assert tracker.start_sync()
    _wait(tracker)
    assert tracker.view().warnings == []


# ---- 重新登入：儀表板長時間開著，券商登入會過期 ----
class ExpiringBroker:
    """模擬會過期的券商登入：expired 後每個查詢都失敗，重新登入會建立新的實例。"""

    def __init__(self, name: str, log: list[str]) -> None:
        self.name = name
        self.expired = False
        self.log = log
        log.append(f"login {name}")

    def fetch_new_trades(self):
        if self.expired:
            raise ValueError("EOF while parsing a value at line 1 column 0")
        return []

    def fetch_holdings(self):
        if self.expired:
            raise ValueError("EOF while parsing a value at line 1 column 0")
        return {}

    def close(self) -> None:
        self.log.append(f"logout {self.name}")


def _relogin_tracker(clock, log, fail_login=False, **kwargs):
    created: list[ExpiringBroker] = []

    def login(name):
        if fail_login:
            log.append(f"login {name} 失敗")
            raise ConnectionError("連不上")
        created.append(ExpiringBroker(name, log))
        return created[-1]

    first = ExpiringBroker("taishin", log)
    created.append(first)
    tracker = Tracker(_storage(), [first], MockQuotes(clock=clock), clock=clock, login=login, **kwargs)
    return tracker, created


def test_failed_query_relogins_and_retries_once():
    clock, log = Clock(NOW), []
    tracker, created = _relogin_tracker(clock, log, relogin_on_error=True)
    created[0].expired = True
    r = tracker.refresh()
    assert log == ["login taishin", "logout taishin", "login taishin"]
    assert tracker.sources == [created[1]]
    assert not any("EOF" in w for w in r.warnings)  # 重查成功，舊的錯誤不再顯示


def test_relogin_on_error_can_be_turned_off():
    clock, log = Clock(NOW), []
    tracker, created = _relogin_tracker(clock, log, relogin_on_error=False)
    created[0].expired = True
    r = tracker.refresh()
    assert log == ["login taishin"]
    assert any("taishin 查詢成交失敗" in w for w in r.warnings)


def test_relogin_after_configured_hours():
    clock, log = Clock(NOW), []
    tracker, _ = _relogin_tracker(clock, log, relogin_after=timedelta(hours=6))
    clock.t = NOW + timedelta(hours=5, minutes=59)
    tracker.refresh()
    assert log == ["login taishin"]
    clock.t = NOW + timedelta(hours=6)
    tracker.refresh()
    assert log == ["login taishin", "logout taishin", "login taishin"]
    clock.t = NOW + timedelta(hours=7)
    tracker.refresh()
    assert len(log) == 3  # 剛重新登入，不會每次同步都登入


def test_failed_relogin_warns_and_retries_next_sync():
    clock, log = Clock(NOW), []
    tracker, created = _relogin_tracker(clock, log, fail_login=True, relogin_on_error=True)
    created[0].expired = True
    r = tracker.refresh()
    assert any("taishin 重新登入失敗" in w for w in r.warnings)
    assert tracker.sources == []
    clock.t = NOW + timedelta(hours=1)
    tracker.refresh()
    assert log.count("login taishin 失敗") == 2  # 下次同步再試


def test_broker_that_never_logged_in_is_not_retried():
    """帳密錯誤的券商不能一直重試，避免被鎖。"""
    clock, log = Clock(NOW), []

    def login(name):
        log.append(name)
        raise AssertionError("不該重新登入")

    tracker = Tracker(
        _storage(), [FailingSource()], MockQuotes(clock=clock), clock=clock, login=login, relogin_on_error=True
    )
    tracker._logged_in_at = {}  # 模擬從沒登入成功
    tracker.refresh()
    assert log == []


def test_relogin_settings_from_env(monkeypatch, tmp_path):
    from mymoney.config import load_settings

    monkeypatch.setenv("MYMONEY_RELOGIN_HOURS", "0")
    monkeypatch.setenv("MYMONEY_RELOGIN_ON_ERROR", "false")
    s = load_settings(env_file=None)
    assert (s.relogin_hours, s.relogin_on_error) == (0, False)
    tracker = Tracker.from_settings(Settings(db_path=tmp_path / "x.db", relogin_hours=0), Storage(":memory:"))
    assert tracker.relogin_after is None and tracker.relogin_on_error
    monkeypatch.delenv("MYMONEY_RELOGIN_HOURS")
    monkeypatch.delenv("MYMONEY_RELOGIN_ON_ERROR")
    s = load_settings(env_file=None)
    assert (s.relogin_hours, s.relogin_on_error) == (6, True)


class NamedQuotes:
    """會回股名的報價來源；fail_on 內的代號一被查就出錯。"""

    name = "named"

    def __init__(self, names, fail_on=()) -> None:
        self.names = names
        self.fail_on = set(fail_on)
        self.calls: list[list[str]] = []

    def fetch_quotes(self, symbols):
        self.calls.append(list(symbols))
        if self.fail_on & set(symbols):
            raise ConnectionError("網路中斷")
        return {s: Quote(s, Decimal("100"), NOW, self.names[s]) for s in symbols if s in self.names}


def _trade(trade_id, symbol, side, minute):
    at = NOW.replace(hour=10, minute=minute)
    return Trade("manual", trade_id, symbol, side, 1000, Decimal("100"), Decimal(0), Decimal(0), at)


def _storage_with_sold_stock():
    st = _storage()
    st.add_trades(
        [
            _trade("a", "3088", Side.BUY, 0),
            _trade("b", "3498", Side.BUY, 1),
            _trade("c", "3498", Side.SELL, 2),
        ],
        recorded_at=NOW,
    )
    return st


def test_sold_out_stock_name_is_looked_up_once_and_kept():
    clock = Clock(NOW)
    st = _storage_with_sold_stock()
    quotes = NamedQuotes({"3088": "艾訊", "3498": "陽程"})
    tracker = Tracker(st, [], quotes, clock=clock)
    tracker.refresh()
    assert st.stock_names() == {"3088": "艾訊", "3498": "陽程"}
    assert quotes.calls == [["3088"], ["3498"]]
    tracker.refresh()
    assert quotes.calls[2:] == [["3088"]]  # 已有股名就不再補查


def test_name_survives_after_selling_everything():
    st = _storage()
    st.add_trades([_trade("a", "3088", Side.BUY, 0)], recorded_at=NOW)
    quotes = NamedQuotes({"3088": "艾訊"})
    tracker = Tracker(st, [], quotes, clock=Clock(NOW))
    tracker.refresh()
    st.add_trades([_trade("b", "3088", Side.SELL, 1)], recorded_at=NOW)
    r = tracker.refresh()
    assert r.snapshot.positions == ()
    assert st.stock_names() == {"3088": "艾訊"}
    assert quotes.calls == [["3088"]]


def test_missing_name_does_not_affect_sync_and_retries_next_day():
    for quotes in (NamedQuotes({"3088": "艾訊"}), NamedQuotes({"3088": "艾訊"}, fail_on=["3498"])):
        clock = Clock(NOW)
        st = _storage_with_sold_stock()
        tracker = Tracker(st, [], quotes, clock=clock)
        r = tracker.refresh()
        tracker.refresh()
        assert r.warnings == []
        assert r.snapshot is not None
        assert st.stock_names() == {"3088": "艾訊"}
        assert quotes.calls.count(["3498"]) == 1  # 同一天不重查
        clock.t = NOW + timedelta(days=1)
        tracker.refresh()
        assert quotes.calls.count(["3498"]) == 2
