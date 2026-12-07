"""台新新版 SDK 介接測試：用假的 SDK 物件驗證欄位轉換與去重。欄位名稱取自官方文件，數值為示範用。"""

from datetime import datetime
from decimal import Decimal
from types import SimpleNamespace

import pytest

from mymoney.brokers.taishin import (
    OrderFillTracker,
    TaishinApiError,
    TaishinBroker,
    fill_row,
    holdings_from_inventories,
    pick_account,
    unwrap,
)
from mymoney.config import TaishinSettings
from mymoney.fees import FeeSchedule
from mymoney.models import Side

NOW = datetime(2026, 12, 7, 10, 0)
TODAY = "20261207"


def fill(qty, price="600", order_no="A0001", side="Buy", day=TODAY):
    return SimpleNamespace(
        order_no=order_no, symbol="2330", buy_sell=side, filled_qty=qty, filled_price=price, filled_date=day
    )


def rows(*objs):
    return [fill_row(o, TODAY) for o in objs]


def test_fill_row_fields_and_enum_side():
    r = fill_row(fill(1000, side=SimpleNamespace(name="Sell")), TODAY)
    assert (r.day, r.order_no, r.symbol, r.side, r.quantity, r.price) == (
        TODAY,
        "A0001",
        "2330",
        Side.SELL,
        1000,
        Decimal("600"),
    )
    assert fill_row(fill(1000, side="?"), TODAY) is None
    assert (
        fill_row({"order_no": "x", "symbol": "2330", "buy_sell": "Buy", "filled_qty": 0, "filled_price": 1}, TODAY)
        is None
    )


def test_per_fill_rows_are_summed_and_only_increments_reported():
    tr = OrderFillTracker(FeeSchedule())
    first = tr.new_trades(rows(fill(1000, "600")), NOW)
    assert [(t.quantity, t.price, t.trade_id) for t in first] == [(1000, Decimal("600"), "20261207-A0001-1000")]
    # 同一委託又成交 1000 股 @ 602；明細回傳兩筆
    second = tr.new_trades(rows(fill(1000, "600"), fill(1000, "602")), NOW)
    assert [(t.quantity, t.price, t.trade_id) for t in second] == [(1000, Decimal("602"), "20261207-A0001-2000")]
    assert tr.new_trades(rows(fill(1000, "600"), fill(1000, "602")), NOW) == []


def test_order_summary_rows_also_work():
    tr = OrderFillTracker(FeeSchedule())
    tr.new_trades(rows(fill(1000, "600")), NOW)
    # 委託彙總格式：累計 2000 股、均價 601
    t = tr.new_trades(rows(fill(2000, "601")), NOW)[0]
    assert (t.quantity, t.price) == (1000, Decimal("602"))


def test_seed_after_restart_prevents_double_count():
    tr = OrderFillTracker(FeeSchedule())
    known = tr.new_trades(rows(fill(1000, "600")), NOW)
    restarted = OrderFillTracker(FeeSchedule())
    restarted.seed(known)
    assert restarted.new_trades(rows(fill(1000, "600")), NOW) == []
    assert restarted.new_trades(rows(fill(1000, "600"), fill(500, "601")), NOW)[0].quantity == 500


def test_estimated_costs_on_sell():
    t = OrderFillTracker(FeeSchedule()).new_trades(rows(fill(1000, "600", side="Sell")), NOW)[0]
    assert t.fees_estimated and t.fee == Decimal("855") and t.tax == Decimal("1800")


def test_unwrap_result_wrapper():
    assert unwrap(SimpleNamespace(is_success=True, data=[1], message=None)) == [1]
    with pytest.raises(TaishinApiError, match="憑證"):
        unwrap(SimpleNamespace(is_success=False, data=None, message="憑證錯誤"))
    assert unwrap([1, 2]) == [1, 2]


def test_holdings_from_inventories_cash_only():
    data = SimpleNamespace(
        position_summaries=[
            SimpleNamespace(symbol="2330", order_type="0", current_quantity="2000"),
            SimpleNamespace(symbol="2317", order_type="3", current_quantity="1000"),  # 融資
        ]
    )
    assert holdings_from_inventories(data) == {"2330": 2000}


def test_pick_account():
    a = SimpleNamespace(account="111", account_type="stk")
    b = SimpleNamespace(account="222", account_type="stk")
    assert pick_account([a], "") is a
    assert pick_account([a, b], "222") is b
    with pytest.raises(TaishinApiError, match="TAISHIN_ACCOUNT"):
        pick_account([a, b], "")


class FakeSdk:
    def __init__(self):
        self.login_args = None
        self.fills = []
        self.stock = SimpleNamespace(
            get_filled_detail=lambda account: SimpleNamespace(is_success=True, data=list(self.fills), message=None)
        )
        self.accounting = SimpleNamespace(
            inventories=lambda account: SimpleNamespace(
                is_success=True,
                data=SimpleNamespace(
                    position_summaries=[SimpleNamespace(symbol="2330", order_type="0", current_quantity="1000")]
                ),
                message=None,
            )
        )

    def login(self, *args):
        self.login_args = args
        return [SimpleNamespace(account="9800001", account_type="stk")]


SETTINGS = TaishinSettings("A123456789", "pw", "C:/cert.pfx", "certpw", "")


def test_broker_flow_with_throttle():
    fake = FakeSdk()
    ticks = iter([0.0, 5.0, 20.0])
    broker = TaishinBroker(
        SETTINGS,
        FeeSchedule(),
        (),
        15,
        lambda: SimpleNamespace(TaishinSDK=lambda: fake),
        lambda: NOW,
        lambda: next(ticks),
    )
    assert fake.login_args == ("A123456789", "pw", "C:/cert.pfx", "certpw")
    fake.fills.append(fill(1000))
    assert [t.quantity for t in broker.fetch_new_trades()] == [1000]
    fake.fills.append(fill(1000))
    assert broker.fetch_new_trades() == []  # 15 秒內不重查
    assert [t.quantity for t in broker.fetch_new_trades()] == [1000]
    assert broker.fetch_holdings() == {"2330": 1000}


def test_missing_settings_listed():
    with pytest.raises(RuntimeError, match="TAISHIN_CERT_PATH"):
        TaishinBroker(TaishinSettings("id", "pw"), FeeSchedule(), sdk_loader=lambda: None)
