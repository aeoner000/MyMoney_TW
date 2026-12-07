"""帳本計算測試。數字為手算可驗證的示範值，不代表實際交易。"""

from datetime import datetime
from decimal import Decimal

import pytest

from mymoney.ledger import LedgerError, build_snapshot, holdings_by_symbol
from mymoney.models import CashFlow, CashFlowKind, Quote, Side, Trade

T0 = datetime(2026, 12, 7, 9, 0)
D = Decimal


def trade(tid, side, qty, price, fee="0", tax="0", minute=0, symbol="2330"):
    return Trade("test", tid, symbol, side, qty, D(price), D(fee), D(tax), T0.replace(minute=minute))


DEPOSIT = [CashFlow("f1", CashFlowKind.DEPOSIT, D("1000000"), T0)]
AT = T0.replace(minute=30)


def test_buy_reduces_cash_and_fee_goes_into_cost():
    s = build_snapshot(DEPOSIT, [trade("1", Side.BUY, 1000, "500", fee="713", minute=1)], {}, AT)
    assert s.cash == D("1000000") - D("500000") - D("713")
    assert s.positions[0].avg_cost == D("500.713")
    # 沒有報價時以含手續費的成本計市值，本金價值暫等於投入本金
    assert s.total_equity == D("1000000")
    assert s.missing_quotes == ("2330",)


def test_partial_sell_realizes_pnl_on_average_cost():
    trades = [
        trade("1", Side.BUY, 1000, "100", minute=1),
        trade("2", Side.BUY, 1000, "200", minute=2),
        trade("3", Side.SELL, 1000, "180", fee="10", tax="540", minute=3),
    ]
    s = build_snapshot(DEPOSIT, trades, {}, AT)
    # 平均成本 150；賣 1000 股淨收 180000-550=179450，成本 150000
    assert s.realized_pnl == D("29450")
    assert s.positions[0].quantity == 1000
    assert s.positions[0].avg_cost == D("150")
    assert s.cash == D("1000000") - 100000 - 200000 + D("179450")


def test_sell_all_then_rebuy_starts_fresh_cost():
    trades = [
        trade("1", Side.BUY, 1000, "100", minute=1),
        trade("2", Side.SELL, 1000, "120", minute=2),
        trade("3", Side.BUY, 1000, "90", minute=3),
    ]
    s = build_snapshot(DEPOSIT, trades, {}, AT)
    assert s.realized_pnl == D("20000")
    assert s.positions[0].avg_cost == D("90")


def test_quote_drives_market_value_and_return():
    trades = [trade("1", Side.BUY, 1000, "100", minute=1)]
    quotes = {"2330": Quote("2330", D("110"), T0.replace(minute=4), "台積電")}
    s = build_snapshot(DEPOSIT, trades, quotes, AT)
    assert s.market_value == D("110000")
    assert s.unrealized_pnl == D("10000")
    assert s.total_return == D("10000")
    assert s.total_return_pct == D("1")
    assert s.positions[0].name == "台積電"


def test_future_trades_flows_and_quotes_are_ignored():
    trades = [trade("1", Side.BUY, 1000, "100", minute=40)]
    quotes = {"2330": Quote("2330", D("999"), T0.replace(minute=40))}
    flows = [*DEPOSIT, CashFlow("f2", CashFlowKind.DEPOSIT, D("5"), T0.replace(minute=40))]
    s = build_snapshot(flows, trades, quotes, AT)
    assert s.positions == ()
    assert s.cash == D("1000000")
    assert s.net_deposit == D("1000000")


def test_buy_before_sell_at_same_timestamp():
    trades = [trade("b", Side.SELL, 1000, "100", minute=1), trade("a", Side.BUY, 1000, "100", minute=1)]
    s = build_snapshot(DEPOSIT, trades, {}, AT)
    assert s.positions == ()


def test_oversell_is_rejected_with_hint():
    with pytest.raises(LedgerError, match="期初持股"):
        build_snapshot(DEPOSIT, [trade("1", Side.SELL, 1000, "100", minute=1)], {}, AT)


def test_withdraw_and_dividend():
    flows = [
        *DEPOSIT,
        CashFlow("f2", CashFlowKind.WITHDRAW, D("300000"), T0.replace(minute=1)),
        CashFlow("f3", CashFlowKind.DIVIDEND, D("2500"), T0.replace(minute=2)),
    ]
    s = build_snapshot(flows, [], {}, AT)
    assert s.net_deposit == D("700000")
    assert s.cash == D("702500")
    assert s.dividend_income == D("2500")
    assert s.total_return == D("2500")  # 股利算報酬，不算投入本金


def test_stock_dividend_at_zero_price_lowers_average_cost():
    trades = [trade("1", Side.BUY, 1000, "100", minute=1), trade("2", Side.BUY, 100, "0", minute=2)]
    s = build_snapshot(DEPOSIT, trades, {}, AT)
    assert s.positions[0].quantity == 1100
    assert s.positions[0].cost_basis == D("100000")


def test_holdings_by_symbol():
    trades = [
        trade("1", Side.BUY, 2000, "1", minute=1),
        trade("2", Side.SELL, 2000, "1", minute=2),
        trade("3", Side.BUY, 50, "1", minute=3, symbol="0050"),
    ]
    assert holdings_by_symbol(trades) == {"0050": 50}


def test_fee_rebate_is_return_not_deposit():
    flows = [*DEPOSIT, CashFlow("r1", CashFlowKind.FEE_REBATE, D("1026"), T0.replace(minute=1))]
    s = build_snapshot(flows, [], {}, AT)
    assert s.net_deposit == D("1000000")
    assert s.fee_rebates == D("1026")
    assert s.dividend_income == 0
    assert s.total_return == D("1026")


def test_monthly_rebates_group_by_broker_and_month():
    from datetime import datetime

    from mymoney.fees import FeeSchedule
    from mymoney.ledger import monthly_rebates

    schedules = {"taishin": FeeSchedule(discount=D("0.3"), monthly_rebate=True), "kgi": FeeSchedule(discount=D("0.6"))}

    def mk(broker, tid, fee, at):
        return Trade(broker, tid, "2330", Side.BUY, 1000, D("1000"), D(fee), D("0"), at)

    trades = [
        mk("taishin", "1", "1425", datetime(2026, 11, 3, 9)),
        mk("taishin", "2", "20", datetime(2026, 11, 30, 13)),
        mk("taishin", "3", "1425", datetime(2026, 12, 1, 9)),
        mk("kgi", "4", "855", datetime(2026, 11, 3, 9)),  # 日扣，不退
    ]
    out = monthly_rebates(trades, lambda b: schedules.get(b, FeeSchedule()))
    assert [(r.broker, r.month, r.fee_total, r.amount, r.pay_at) for r in out] == [
        ("taishin", "2026-11", D("1445"), D("1011"), datetime(2026, 12, 10)),
        ("taishin", "2026-12", D("1425"), D("997"), datetime(2027, 1, 10)),
    ]
    assert out[0].flow_id == "auto-rebate-taishin-2026-11"


def test_rebate_receivable_counts_in_equity_not_cash():
    s = build_snapshot(DEPOSIT, [], {}, AT, rebate_receivable=D("997"))
    assert s.cash == D("1000000")
    assert s.total_equity == D("1000997")
    assert s.total_return == D("997")
