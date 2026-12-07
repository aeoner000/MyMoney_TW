"""期初持股測試：台新庫存解析、寫入與刪除的原子性、只補差額、剩餘資金不變、不算進月退。

股票代號、股數、價格皆為測試用假資料，不代表真實持股。
"""

from datetime import datetime
from decimal import Decimal
from types import SimpleNamespace

import pytest

from mymoney.brokers.taishin import positions_from_inventories
from mymoney.config import Settings
from mymoney.fees import FeeSchedule
from mymoney.ledger import monthly_rebates
from mymoney.models import BrokerPosition, CashFlow, CashFlowKind, Side, Trade, opening_flow_id
from mymoney.quotes.mock import MockQuotes
from mymoney.service import OpeningPlan, Tracker
from mymoney.storage import Storage

D = Decimal
START = datetime(2026, 12, 7, 8, 0)
NOW = datetime(2026, 12, 8, 10, 0)


class Clock:
    def __init__(self, t: datetime) -> None:
        self.t = t

    def __call__(self) -> datetime:
        return self.t


class FakeTaishin:
    """只提供庫存（含成本）與今日成交的假來源。"""

    name = "taishin"

    def __init__(self, positions: list[BrokerPosition], trades: list[Trade] = ()) -> None:
        self.positions = positions
        self.trades = list(trades)

    def fetch_new_trades(self) -> list[Trade]:
        return self.trades

    def fetch_positions(self) -> list[BrokerPosition] | None:
        return self.positions


def _summary(symbol, qty, cost, avg, order_type="0"):
    return SimpleNamespace(
        symbol=symbol,
        symbol_name="測試股",
        order_type=order_type,
        current_quantity=qty,
        cost=cost,
        average_filled_price=avg,
    )


def test_positions_from_inventories_merges_and_skips_margin():
    data = SimpleNamespace(
        position_summaries=[
            _summary("2330", "300", "180256", "600.00"),
            _summary("2330", "100", "60085", "600.00"),
            _summary("2317", "1000", "100142", "100.00", order_type="3"),  # 融資，不算
        ]
    )
    assert positions_from_inventories(data) == [BrokerPosition("2330", 400, D("240341"), D("600.00"), "測試股")]


def test_opening_plan_trade_total_cost_equals_broker_cost():
    plan = OpeningPlan("taishin", "2330", "", 300, D("180256"), D("600.00"))
    t = plan.to_trade("opening-2330-1", START)
    assert (t.price, t.fee, t.tax) == (D("600.00"), D("256.00"), D(0))
    assert -t.cash_change == D("180256")
    # 均價缺漏時改用總成本換算，手續費不會變負數
    t2 = OpeningPlan("taishin", "2330", "", 3, D("100"), D(0)).to_trade("opening-2330-1", START)
    assert t2.fee >= 0 and -t2.cash_change == D("100")


def test_storage_add_and_delete_opening_together():
    st = Storage(":memory:")
    t = Trade("taishin", "opening-2330-1", "2330", Side.BUY, 300, D("600"), D("256"), D(0), START)
    assert st.add_opening(t, NOW)
    assert not st.add_opening(t, NOW)  # 重複匯入不會重複記
    [flow] = st.list_cash_flows()
    assert (flow.flow_id, flow.kind, flow.amount) == (
        opening_flow_id("taishin", t.trade_id),
        CashFlowKind.DEPOSIT,
        180256,
    )
    with pytest.raises(ValueError):
        st.add_opening(Trade("taishin", "A1", "2330", Side.BUY, 1, D(1), D(0), D(0), START), NOW)
    assert st.delete_opening("taishin", t.trade_id)
    assert st.list_trades() == [] and st.list_cash_flows() == []


def test_storage_add_opening_rolls_back_when_flow_id_taken():
    st = Storage(":memory:")
    t = Trade("taishin", "opening-2330-1", "2330", Side.BUY, 300, D("600"), D("256"), D(0), START)
    st.add_cash_flow(CashFlow(opening_flow_id("taishin", t.trade_id), CashFlowKind.DEPOSIT, D(1), START))
    with pytest.raises(ValueError):
        st.add_opening(t, NOW)
    assert st.list_trades() == []  # 成交也一起回滾


def test_import_opening_only_fills_missing_and_keeps_cash():
    clock = Clock(NOW)
    st = Storage(":memory:")
    st.add_cash_flow(CashFlow("dep", CashFlowKind.DEPOSIT, D("500000"), START, "期初交割戶餘額"))
    # 記帳後已經透過 API 買進 100 股；券商庫存共 400 股，所以期初只該補 300 股
    bought = Trade("taishin", "20261208-A1-100", "2330", Side.BUY, 100, D("610"), D("86"), D(0), NOW)
    src = FakeTaishin([BrokerPosition("2330", 400, D("241342"), D("602.50"))], [bought])
    tracker = Tracker(st, [src], MockQuotes(clock=clock), clock=clock)

    r = tracker.refresh()
    assert r.ledger_error is None
    assert [(d.symbol, d.ledger_qty, d.broker_qty) for d in r.holdings_diffs] == [("2330", 100, 400)]
    cash_before = r.snapshot.cash

    [plan] = tracker.opening_plans()
    assert (plan.quantity, plan.cost) == (300, D("181006.50"))  # 241342 × 300 / 400
    assert tracker.opening_time() == START
    [added] = tracker.import_opening([plan])
    assert added.traded_at == START and added.is_opening

    r = tracker.refresh()
    assert r.holdings_diffs == []
    assert tracker.opening_plans() == []
    assert r.snapshot.cash == cash_before  # 剩餘資金不變
    assert r.snapshot.net_deposit == D("500000") + D("181006.50")  # 投入本金加上持股成本
    assert tracker.import_opening([plan]) == []  # 用舊的匯入計畫再按一次，不會重複記帳


def test_opening_fee_not_in_monthly_rebate():
    s = Settings(broker_fees={"taishin": FeeSchedule(discount=D("0.3"), monthly_rebate=True)})
    opening = Trade("taishin", "opening-2330-1", "2330", Side.BUY, 1000, D("600"), D("855"), D(0), START)
    normal = Trade("taishin", "20261208-A1-1000", "2317", Side.BUY, 1000, D("100"), D("142"), D(0), NOW)
    [r] = monthly_rebates([opening, normal], s.fees_for)
    assert r.fee_total == D("142")


class FailingTrades(FakeTaishin):
    def fetch_new_trades(self):
        raise ConnectionError("查成交逾時")


def _auto_tracker(src):
    clock = Clock(NOW)
    st = Storage(":memory:")
    st.add_cash_flow(CashFlow("dep", CashFlowKind.DEPOSIT, D("500000"), START))
    return st, Tracker(st, [src], MockQuotes(clock=clock), clock=clock, auto_opening=True)


def test_auto_opening_imports_once_and_keeps_cash():
    src = FakeTaishin([BrokerPosition("2330", 300, D("180256"), D("600.00"))])
    _, tracker = _auto_tracker(src)
    r = tracker.refresh()
    assert [t.symbol for t in r.opening_imported] == ["2330"]
    assert r.holdings_diffs == [] and r.snapshot.cash == D("500000")
    assert r.snapshot.net_deposit == D("680256")

    # 之後券商多出來的股數（例如配股）只提示，不再自動補
    src.positions = [BrokerPosition("2330", 330, D("180256"), D("546.23"))]
    r = tracker.refresh()
    assert r.opening_imported == []
    assert [(d.ledger_qty, d.broker_qty) for d in r.holdings_diffs] == [(300, 330)]


def test_auto_opening_skipped_when_trade_query_failed():
    st, tracker = _auto_tracker(FailingTrades([BrokerPosition("2330", 300, D("180256"), D("600.00"))]))
    r = tracker.refresh()
    assert r.opening_imported == [] and st.list_trades() == []  # 可能漏抓今日成交，不能當期初
