"""凱基介接測試：用假的 kgisuperpy 驗證欄位轉換。欄位名稱取自官方文件範例，數值為示範用。"""

from datetime import datetime
from decimal import Decimal
from types import SimpleNamespace

import pandas as pd
import pytest

from mymoney.brokers.kgi import KgiBroker, UnsupportedTradeError, deal_shares, holdings_from_inventory, row_to_trade
from mymoney.config import KgiSettings
from mymoney.fees import FeeSchedule
from mymoney.models import Side

ROW = {
    "Account": "0000000",
    "StockID": "2883",
    "Market": "0",
    "MarketNo": "00012",
    "Side": "B",
    "Price": "16.2",
    "DealQty": "2",
    "OrdClass": "0",
    "OrdLot": "0",
    "OrderFunc": "F",
    "OrderNo": "k0001",
    "ReportTime": "103922",
    "TradeDate": "20261207",
}


def test_row_to_trade_board_lot():
    t = row_to_trade(ROW, FeeSchedule())
    assert t.broker == "kgi"
    assert t.trade_id == "20261207-k0001-00012"
    assert (t.symbol, t.side, t.quantity, t.price) == ("2883", Side.BUY, 2000, Decimal("16.2"))
    assert t.traded_at == datetime(2026, 12, 7, 10, 39, 22)
    assert t.fees_estimated and t.fee == Decimal("46") and t.tax == 0


def test_odd_lot_and_early_report_time():
    t = row_to_trade({**ROW, "OrdLot": "4", "DealQty": "35", "Side": "S", "ReportTime": "93000"}, FeeSchedule())
    assert t.quantity == 35 and t.side is Side.SELL
    assert t.traded_at == datetime(2026, 12, 7, 9, 30)


def test_non_cash_trades_are_unsupported():
    with pytest.raises(UnsupportedTradeError):
        row_to_trade({**ROW, "OrdClass": "7"}, FeeSchedule())
    with pytest.raises(UnsupportedTradeError):
        deal_shares("1", "9")


def test_inventory_sums_cash_rows_only():
    rows = [
        {"STOCK": "2330", "RQTY": "1000", "OTYPE": "0"},
        {"STOCK": "2330", "RQTY": "500", "OTYPE": "0"},
        {"STOCK": "2317", "RQTY": "3000", "OTYPE": "3"},  # 融資，不算
    ]
    assert holdings_from_inventory(rows) == {"2330": 1500}


class FakeApi:
    """仿實測：登入後要 set_Account 選帳號，才會出現 Account。帳號為測試用假值。"""

    def __init__(self, rows):
        self._rows = rows
        self.selected = None
        self.logged_out = False

    def show_account(self):
        return [
            {"account": "0000001", "account_flag": "證券", "broker_id": "0000"},
            {"account": "0000002", "account_flag": "期貨", "broker_id": "0000"},
        ]

    def set_Account(self, account):
        self.selected = account
        self.Account = SimpleNamespace(
            ExecReport=lambda: pd.DataFrame(self._rows),
            Inventory=lambda FType: [{"STOCK": "2883", "RQTY": "2000", "OTYPE": "0"}],
        )

    def logout(self):
        self.logged_out = True


def test_broker_polls_with_throttle_and_reports_skips():
    api = FakeApi([ROW, {**ROW, "OrdClass": "7", "MarketNo": "9"}])
    calls = []
    sdk = SimpleNamespace(login=lambda pid, pwd, sim: calls.append((pid, sim)) or api)
    ticks = iter([0.0, 5.0, 20.0])
    broker = KgiBroker(KgiSettings("A123", "pw", True), FeeSchedule(), 15, lambda: sdk, lambda: next(ticks))

    assert calls == [("A123", True)]
    assert api.selected == "0000001"  # 只有一個證券帳號時自動選它
    assert len(broker.fetch_new_trades()) == 1
    assert len(broker.skipped) == 1
    assert broker.fetch_new_trades() == []  # 5 秒內不重查
    assert len(broker.fetch_new_trades()) == 1
    assert broker.fetch_holdings() == {"2883": 2000}
    broker.close()
    assert api.logged_out


def test_missing_credentials():
    with pytest.raises(RuntimeError, match="KGI_PERSON_ID"):
        KgiBroker(KgiSettings(), FeeSchedule(), sdk_loader=lambda: None)


def test_login_failure_without_account_is_reported():
    sdk = SimpleNamespace(login=lambda pid, pwd, sim: SimpleNamespace(person_id=pid))
    with pytest.raises(RuntimeError, match="凱基登入失敗"):
        KgiBroker(KgiSettings("A123", "pw", False), FeeSchedule(), sdk_loader=lambda: sdk)


def test_pick_stock_account():
    from mymoney.brokers.kgi import pick_stock_account

    rows = [{"account": "1", "account_flag": "證券"}, {"account": "2", "account_flag": "證券"}]
    assert pick_stock_account(rows, "2") == "2"
    with pytest.raises(RuntimeError, match="KGI_ACCOUNT"):
        pick_stock_account(rows, "")
    with pytest.raises(RuntimeError, match="找不到"):
        pick_stock_account(rows, "9")
    with pytest.raises(RuntimeError, match="沒有任何證券帳號"):
        pick_stock_account([{"account": "3", "account_flag": "期貨"}], "")
