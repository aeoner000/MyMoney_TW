"""帳本計算測試。數字為手算可驗證的示範值，不代表實際交易。"""

from datetime import datetime
from decimal import Decimal

import pytest

from mymoney.ledger import LedgerError, build_snapshot
from mymoney.models import CashFlow, CashFlowKind, Quote, Side, Trade

T0 = datetime(2026, 12, 7, 9, 0)
D = Decimal


def trade(tid, side, qty, price, fee="0", tax="0", minute=0, symbol="2330"):
    return Trade("test", tid, symbol, side, qty, D(price), D(fee), D(tax),
                 T0.replace(minute=minute))


DEPOSIT = [CashFlow("f1", CashFlowKind.DEPOSIT, D("1000000"), T0)]


def test_buy_reduces_cash_and_sets_avg_cost_with_fee():
    s = build_snapshot(DEPOSIT, [trade("1", Side.BUY, 1000, "500", fee="713", minute=1)], {},
                       T0.replace(minute=5))
    assert s.cash == D("1000000") - D("500000") - D("713")
    assert s.positions[0].avg_cost == D("500.713")
    # 沒有報價時以含手續費的成本計市值，本金價值暫等於投入本金
    assert s.total_equity == D("1000000")
    assert s.unrealized_pnl == 0


def test_partial_sell_realizes_pnl_on_average_cost():
    trades = [
        trade("1", Side.BUY, 1000, "100", minute=1),
        trade("2", Side.BUY, 1000, "200", minute=2),
        trade("3", Side.SELL, 1000, "180", fee="10", tax="540", minute=3),
    ]
    s = build_snapshot(DEPOSIT, trades, {}, T0.replace(minute=5))
    # 平均成本 150；賣 1000 股淨收 180000-550=179450，成本 150000
    assert s.realized_pnl == D("29450")
    assert s.positions[0].quantity == 1000
    assert s.positions[0].avg_cost == D("150")
    assert s.cash == D("1000000") - 100000 - 200000 + D("179450")


def test_quote_drives_market_value_and_return():
    trades = [trade("1", Side.BUY, 1000, "100", minute=1)]
    quotes = {"2330": Quote("2330", D("110"), T0.replace(minute=4))}
    s = build_snapshot(DEPOSIT, trades, quotes, T0.replace(minute=5))
    assert s.market_value == D("110000")
    assert s.unrealized_pnl == D("10000")
    assert s.total_return == D("10000")
    assert s.total_return_pct == D("1")


def test_future_trades_and_quotes_are_ignored():
    trades = [trade("1", Side.BUY, 1000, "100", minute=10)]
    quotes = {"2330": Quote("2330", D("999"), T0.replace(minute=10))}
    s = build_snapshot(DEPOSIT, trades, quotes, T0.replace(minute=5))
    assert s.positions == ()
    assert s.cash == D("1000000")


def test_oversell_is_rejected():
    with pytest.raises(LedgerError):
        build_snapshot(DEPOSIT, [trade("1", Side.SELL, 1000, "100", minute=1)], {},
                       T0.replace(minute=5))


def test_withdraw_reduces_net_deposit():
    flows = DEPOSIT + [CashFlow("f2", CashFlowKind.WITHDRAW, D("300000"), T0.replace(minute=1))]
    s = build_snapshot(flows, [], {}, T0.replace(minute=5))
    assert s.net_deposit == D("700000")
    assert s.cash == D("700000")
