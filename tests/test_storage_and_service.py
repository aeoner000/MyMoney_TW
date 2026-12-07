"""儲存與同步流程測試：成交寫入冪等、Decimal 不失真、模擬券商可跑完整流程。"""

from datetime import datetime
from decimal import Decimal

from mymoney.brokers.mock import MockBroker
from mymoney.models import CashFlow, CashFlowKind, Side, Trade
from mymoney.service import refresh
from mymoney.storage import Storage

NOW = datetime(2026, 12, 7, 13, 30)


def test_trades_are_idempotent_and_decimal_exact():
    st = Storage(":memory:")
    t = Trade("taishin", "A1", "2330", Side.BUY, 1, Decimal("1000.05"), Decimal("20"),
              Decimal("0"), NOW)
    assert st.add_trades([t], NOW) == 1
    assert st.add_trades([t], NOW) == 0
    assert st.list_trades() == [t]


def test_refresh_with_mock_broker_twice():
    st = Storage(":memory:")
    st.add_cash_flow(CashFlow("f1", CashFlowKind.DEPOSIT, Decimal("2000000"), NOW.replace(hour=8)))
    broker = MockBroker(now=NOW, clock=lambda: NOW)

    added, snap = refresh(broker, st, now=NOW)
    assert added == 3
    assert {p.symbol: p.quantity for p in snap.positions} == {"2330": 1000, "2317": 1000}
    assert all(p.market_price is not None for p in snap.positions)
    assert snap.total_equity == snap.cash + snap.market_value

    added_again, _ = refresh(broker, st, now=NOW.replace(minute=31))
    assert added_again == 0
    assert len(st.equity_history()) == 2


def test_refresh_with_real_clock_keeps_fresh_quotes():
    st = Storage(":memory:")
    _, snap = refresh(MockBroker(), st)
    assert snap.positions
    assert all(p.market_price is not None for p in snap.positions)
