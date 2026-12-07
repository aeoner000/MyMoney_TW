"""對帳單定稿與查詢頻率測試：補回沒開程式的日子、不重複、保留手動與期初持股、失敗重試、查詢間隔。

股票代號、股數、價格、委託書號皆為測試用假資料。
"""

from datetime import date, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace

import pytest

from mymoney.brokers.kgi import statement_trades as kgi_statement
from mymoney.brokers.taishin import statement_trades as taishin_statement
from mymoney.models import BrokerPosition, CashFlow, CashFlowKind, Side, Trade
from mymoney.quotes.mock import MockQuotes
from mymoney.service import Tracker
from mymoney.storage import Storage

D = Decimal
START = datetime(2026, 12, 7, 8, 0)


class Clock:
    def __init__(self, t: datetime) -> None:
        self.t = t

    def __call__(self) -> datetime:
        return self.t


def _t(tid, day, side=Side.BUY, qty=1000, price="100", fee="85", tax="0", broker="taishin", hour=13, month=12):
    return Trade(broker, tid, "2330", side, qty, D(price), D(fee), D(tax), datetime(2026, month, day, hour, 30))


class FakeBroker:
    """今日成交、對帳單、庫存都可以設定的假券商。"""

    name = "taishin"

    def __init__(self) -> None:
        self.today: list[Trade] = []
        self.history: list[Trade] = []
        self.positions: list[BrokerPosition] = []
        self.calls: list[tuple] = []
        self.fail_history = False

    def fetch_new_trades(self):
        self.calls.append(("today",))
        return self.today

    def fetch_history(self, start: date, end: date):
        self.calls.append(("history", start, end))
        if self.fail_history:
            raise ConnectionError("對帳單逾時")
        return [t for t in self.history if start <= t.traded_at.date() <= end]

    def fetch_positions(self):
        self.calls.append(("positions",))
        return self.positions


def _setup(now: datetime, deposit_at: datetime = START, sync_seconds: int = 0):
    clock = Clock(now)
    st = Storage(":memory:")
    st.add_cash_flow(CashFlow("dep", CashFlowKind.DEPOSIT, D("1000000"), deposit_at, "期初交割戶"))
    broker = FakeBroker()
    tracker = Tracker(st, [broker], MockQuotes(clock=clock), clock=clock, sync_seconds=sync_seconds)
    return clock, st, broker, tracker


# ---- 對帳單解析 ----
def test_taishin_statement_uses_actual_fee_and_amount():
    rec = SimpleNamespace(
        filled_date="20261208",
        order_no="k0001",
        filled_no="1234567",
        symbol="2330",
        buy_sell="S",
        order_type="0",
        filled_qty="300",
        filled_amount="180100",
        filled_price="600.3333",
        fee="256",
        tax="540",
    )
    margin = SimpleNamespace(**{**vars(rec), "filled_no": "1234568", "order_type": "3", "order_type_name": "融資"})
    skipped: list[str] = []
    [t] = taishin_statement(SimpleNamespace(filled_records=[rec, margin]), skipped)
    assert t.trade_id == "20261208-k0001-F1234567"
    assert (t.side, t.quantity, t.fee, t.tax, t.fees_estimated) == (Side.SELL, 300, D(256), D(540), False)
    assert t.gross_amount.quantize(D("0.01")) == D("180100.00")  # 價金等於券商成交金額
    assert t.traded_at == datetime(2026, 12, 8, 13, 30)
    assert len(skipped) == 1 and "融資" in skipped[0]


def test_kgi_statement_day_trade_legs_and_summary():
    def row(desc, bs, qty="1000", amt="100000", fee="85", tax="0", seq="A0001"):
        return {
            "TradeDate": "20261208",
            "TERMSEQNO": seq,
            "Descript": desc,
            "BS": bs,
            "Symbol": "2330",
            "QTY": qty,
            "AMT": amt,
            "PRICE": "100",
            "FEE": fee,
            "TAX": tax,
            "ordClass": "0",
        }

    rows = [
        row("現股當沖", "N", amt="0", fee="0"),  # 損益彙總，略過
        row("現買當沖", "N"),
        row("現賣當沖", "N", amt="101000", tax="151"),
        row("零股買進", "B", qty="5", amt="500", fee="1", seq="A0002"),
        {**row("融資買進", "B", seq="A0003"), "ordClass": "3"},
    ]
    skipped: list[str] = []
    trades = kgi_statement(rows, skipped)
    assert [(t.trade_id, t.side, t.quantity) for t in trades] == [
        ("20261208-A0001-B1", Side.BUY, 1000),
        ("20261208-A0001-S1", Side.SELL, 1000),
        ("20261208-A0002-B1", Side.BUY, 5),
    ]
    assert trades[1].tax == D(151) and trades[1].gross_amount == D(101000)
    assert len(skipped) == 1
    assert kgi_statement(rows) == trades  # 重查結果相同，序號穩定


# ---- 資料庫 ----
def test_replace_history_keeps_manual_and_opening():
    st = Storage(":memory:")
    live = _t("20261208-A1-1000", 8, fee="80")  # 即時成交（估算手續費）
    manual = _t("manual-x", 8, qty=5)
    opening = _t("opening-2330-1", 7, hour=8)
    st.add_trades([live, manual], START)
    st.add_opening(opening, START)
    official = _t("20261208-A1-F1", 8, fee="85")
    assert st.replace_history("taishin", date(2026, 12, 8), date(2026, 12, 8), [official], START) == 1
    assert {t.trade_id for t in st.list_trades()} == {"manual-x", "opening-2330-1", "20261208-A1-F1"}
    assert st.finalized_through("taishin") == date(2026, 12, 8)
    assert st.finalized_through("kgi") is None
    with pytest.raises(ValueError):  # 不在範圍內的成交不能寫，避免定稿範圍外的資料被改
        st.replace_history("taishin", date(2026, 12, 9), date(2026, 12, 9), [official], START)


# ---- 同步流程 ----
def test_missed_days_are_backfilled_once_and_replace_live_trades():
    clock, st, broker, tracker = _setup(datetime(2026, 12, 10, 10, 0))
    st.add_trades([_t("20261208-A1-1000", 8, fee="80")], START)  # 12/8 只記到即時成交
    broker.history = [_t("20261208-A1-F1", 8), _t("20261209-B1-F1", 9, side=Side.SELL, qty=500, tax="150")]

    r = tracker.refresh()
    [f] = r.finalized
    assert (f.start, f.end, f.trades) == (date(2026, 12, 7), date(2026, 12, 9), 2)
    assert {t.trade_id for t in st.list_trades()} == {"20261208-A1-F1", "20261209-B1-F1"}
    assert r.snapshot.positions[0].quantity == 500

    broker.calls.clear()
    clock.t += timedelta(hours=1)
    assert tracker.refresh().finalized == []
    assert not any(c[0] == "history" for c in broker.calls)  # 已定稿，不再查對帳單

    clock.t = datetime(2026, 12, 11, 9, 30)  # 隔天只補 12/10
    tracker.refresh()
    assert ("history", date(2026, 12, 10), date(2026, 12, 10)) in broker.calls


def test_history_starts_next_day_when_deposit_after_open():
    _, _st, broker, tracker = _setup(datetime(2026, 12, 9, 10, 0), deposit_at=datetime(2026, 12, 7, 20, 0))
    tracker.refresh()
    assert ("history", date(2026, 12, 8), date(2026, 12, 8)) in broker.calls


def test_no_deposit_no_backfill():
    clock = Clock(datetime(2026, 12, 9, 10, 0))
    broker = FakeBroker()
    Tracker(Storage(":memory:"), [broker], MockQuotes(clock=clock), clock=clock).refresh()
    assert not any(c[0] == "history" for c in broker.calls)


def test_history_failure_retries_and_blocks_opening_import():
    clock, st, broker, tracker = _setup(datetime(2026, 12, 9, 10, 0))
    broker.fail_history = True
    broker.positions = [BrokerPosition("2330", 1000, D("100085"), D("100"))]
    r = tracker.refresh()
    assert any("對帳單失敗" in w for w in r.warnings)
    assert st.finalized_through("taishin") is None
    assert tracker.opening_plans() == []  # 過去成交沒補齊前，不能補期初持股

    broker.fail_history = False
    clock.t += timedelta(hours=1)
    r = tracker.refresh()
    assert r.finalized and st.finalized_through("taishin") == date(2026, 12, 8)
    assert [p.symbol for p in tracker.opening_plans()] == ["2330"]


def test_sync_interval_limits_queries_and_force_overrides():
    clock, _st, broker, tracker = _setup(datetime(2026, 12, 7, 10, 0), sync_seconds=3600)
    assert tracker.refresh().synced
    broker.calls.clear()

    clock.t += timedelta(minutes=10)
    r = tracker.refresh()
    assert not r.synced and broker.calls == []  # 沒到時間：不查券商
    assert r.snapshot is not None  # 仍用資料庫重算

    assert tracker.refresh(force=True).synced and broker.calls  # 立即更新
    broker.calls.clear()
    clock.t += timedelta(minutes=59, seconds=56)  # 計時器到點時差幾秒也算到期
    assert tracker.refresh().synced


def test_holdings_diff_updates_without_query_after_import():
    _clock, _st, broker, tracker = _setup(datetime(2026, 12, 7, 10, 0), sync_seconds=3600)
    broker.positions = [BrokerPosition("2330", 1000, D("100085"), D("100"))]
    assert len(tracker.refresh().holdings_diffs) == 1
    tracker.import_opening(tracker.opening_plans())
    broker.calls.clear()
    r = tracker.refresh()
    assert not r.synced and broker.calls == [] and r.holdings_diffs == []


def test_statement_not_ready_keeps_live_trades():
    clock, st, broker, tracker = _setup(datetime(2026, 12, 10, 0, 30))
    st.add_trades([_t("20261209-A1-1000", 9, fee="80")], START)  # 12/9 即時成交
    broker.history = [_t("20261208-B1-F1", 8)]  # 對帳單只有 12/8，12/9 還沒出來

    r = tracker.refresh()
    assert [(f.start, f.end) for f in r.finalized] == [(date(2026, 12, 7), date(2026, 12, 8))]
    assert any("還沒有 2026-12-09" in w for w in r.warnings)
    assert {t.trade_id for t in st.list_trades()} == {"20261208-B1-F1", "20261209-A1-1000"}
    assert st.finalized_through("taishin") == date(2026, 12, 8)
    assert tracker.opening_plans() == []  # 還沒補齊，不提供期初匯入

    broker.history.append(_t("20261209-A1-F1", 9))
    clock.t += timedelta(hours=8)
    tracker.refresh()
    assert st.finalized_through("taishin") == date(2026, 12, 9)
    assert "20261209-A1-F1" in {t.trade_id for t in st.list_trades()}


# ---- 開始記帳前已付、折讓還沒退回的手續費 ----
def _monthly_tracker(now: datetime):
    from mymoney.fees import FeeSchedule

    monthly = FeeSchedule(discount=D("0.3"), monthly_rebate=True, rebate_day=10)
    clock = Clock(now)
    st = Storage(":memory:")
    st.add_cash_flow(CashFlow("dep", CashFlowKind.DEPOSIT, D("1000000"), START))  # 12/7 08:00 開始記帳
    broker = FakeBroker()
    tracker = Tracker(st, [broker], MockQuotes(clock=clock), clock=clock, fees_for=lambda _b: monthly)
    return clock, st, broker, tracker


def test_prestart_months_cover_unpaid_rebates():
    _, _, _, tracker = _monthly_tracker(datetime(2026, 12, 7, 20, 0))
    # 11 月的折讓 12/10 才退、12 月的 1/10 才退，都還沒進交割戶餘額；記帳當天的成交由對帳單定稿，不算在內
    assert tracker.prestart_months("taishin") == (date(2026, 11, 1), date(2026, 12, 6), ["2026-11", "2026-12"])


def test_prestart_fees_count_in_rebates_and_paid_on_day():
    clock, st, broker, tracker = _monthly_tracker(datetime(2026, 12, 7, 20, 0))
    broker.history = [_t("20261105-A1-F1", 5, fee="1000", month=11), _t("20261203-B1-F1", 3, fee="200")]
    r = tracker.refresh()
    assert st.prestart_fees("taishin") == {("taishin", "2026-11"): D(1000), ("taishin", "2026-12"): D(200)}
    assert {(p.month, p.amount) for p in r.pending_rebates} == {("2026-11", D(700)), ("2026-12", D(140))}
    assert r.snapshot.rebate_receivable == D(840)
    assert r.snapshot.cash == D("1000000")  # 剩餘資金不變，持股也不受影響
    assert r.snapshot.positions == ()

    broker.calls.clear()
    clock.t = datetime(2026, 12, 10, 9, 0)  # 11 月折讓退回日
    r = tracker.refresh()
    assert not any(c[0] == "history" and c[1] < date(2026, 12, 7) for c in broker.calls)  # 只查一次
    assert r.snapshot.cash == D("1000700")
    assert [p.month for p in r.pending_rebates] == ["2026-12"]


def test_prestart_fee_query_failure_retries():
    clock, st, broker, tracker = _monthly_tracker(datetime(2026, 12, 7, 20, 0))
    broker.fail_history = True
    r = tracker.refresh()
    assert any("記帳前手續費失敗" in w for w in r.warnings) and st.prestart_fees() == {}
    broker.fail_history = False
    broker.history = [_t("20261105-A1-F1", 5, fee="1000", month=11)]
    clock.t += timedelta(hours=1)
    tracker.refresh()
    assert st.prestart_fees()[("taishin", "2026-11")] == D(1000)
