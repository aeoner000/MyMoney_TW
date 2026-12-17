"""帳本計算測試。數字為手算可驗證的示範值，不代表實際交易。"""

from datetime import date, datetime
from decimal import Decimal

import pytest

from mymoney.ledger import (
    LedgerError,
    MonthlyRebate,
    build_snapshot,
    change_since_previous_day,
    history_points,
    holdings_by_symbol,
    merge_history,
    monthly_gains,
    period_gain,
    prestart_gain_amount,
    realized_by_trade,
    rebate_for_month,
    weighted_gain,
    yearly_gains,
)
from mymoney.models import CashFlow, CashFlowKind, HistoryEvent, HistoryKind, Quote, Side, Trade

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


def test_partial_sell_realizes_pnl_first_in_first_out():
    trades = [
        trade("1", Side.BUY, 1000, "100", minute=1),
        trade("2", Side.BUY, 1000, "200", minute=2),
        trade("3", Side.SELL, 1000, "180", fee="10", tax="540", minute=3),
    ]
    s = build_snapshot(DEPOSIT, trades, {}, AT)
    # 先進先出：賣掉的是 100 那批；淨收 180000-550=179450，成本 100000
    assert s.realized_pnl == D("79450")
    assert s.positions[0].quantity == 1000
    assert s.positions[0].avg_cost == D("200")  # 剩下的是 200 那批
    assert s.cash == D("1000000") - 100000 - 200000 + D("179450")


def test_realized_by_trade_per_sale_adds_up_to_snapshot():
    trades = [
        trade("1", Side.BUY, 1000, "100", minute=1),
        trade("2", Side.BUY, 1000, "200", minute=2),
        trade("3", Side.SELL, 1000, "180", fee="10", tax="540", minute=3),
        trade("4", Side.SELL, 500, "120", minute=4),
        trade("5", Side.BUY, 100, "50", minute=5, symbol="2317"),
    ]
    sales = realized_by_trade(trades)
    assert set(sales) == {("test", "3"), ("test", "4")}  # 只有賣出才有
    assert (sales[("test", "3")].cost, sales[("test", "3")].pnl) == (D("100000"), D("79450"))
    assert sales[("test", "4")].pnl == D("-40000")  # 120×500 − 200×500（第二批）
    assert sales[("test", "4")].pnl_pct == D("-40")
    total = sum((s.pnl for s in sales.values()), D(0))
    assert total == build_snapshot(DEPOSIT, trades, {}, AT).realized_pnl
    with pytest.raises(LedgerError):
        realized_by_trade([trade("9", Side.SELL, 1, "1")])


def test_sell_all_then_rebuy_starts_fresh_cost():
    trades = [
        trade("1", Side.BUY, 1000, "100", minute=1),
        trade("2", Side.SELL, 1000, "120", minute=2),
        trade("3", Side.BUY, 1000, "90", minute=3),
    ]
    s = build_snapshot(DEPOSIT, trades, {}, AT)
    assert s.realized_pnl == D("20000")
    assert s.positions[0].avg_cost == D("90")


# ---- 先進先出：賣出從最早買進的那批扣起，後來買的留在庫存 ----
DAY1, DAY2 = datetime(2026, 12, 16, 13, 30), datetime(2026, 12, 17, 9, 22)
AFTER = DAY2.replace(hour=14)


def at(tid, side, qty, price, when, fee="0", tax="0"):
    return Trade("test", tid, "05239T", side, qty, D(price), D(fee), D(tax), when)


def test_sell_takes_oldest_lot_and_rebought_lot_stays():
    # 昨天 3.98 買 12,000；今天 3.27 買 12,000、3.25 賣 12,000（同一時間記錄）
    trades = [
        at("1", Side.BUY, 12000, "3.98", DAY1, fee="68"),
        at("2", Side.BUY, 12000, "3.27", DAY2, fee="55"),
        at("3", Side.SELL, 12000, "3.25", DAY2, fee="55", tax="117"),
    ]
    sale = realized_by_trade(trades)[("test", "3")]
    assert (sale.cost, sale.pnl) == (D("47828"), D("-9000"))  # 賣掉昨天那批：38,828 − 47,828
    quotes = {"05239T": Quote("05239T", D("3.25"), AFTER)}
    s = build_snapshot(DEPOSIT, trades, quotes, AFTER)
    (p,) = s.positions
    assert (p.quantity, p.buy_price, p.cost_basis) == (12000, D("3.27"), D("39295"))  # 留下今天買回的
    assert p.unrealized_pnl.quantize(D(1)) == D("-295")  # 39,000 − 39,295
    assert s.realized_pnl == D("-9000")


def test_same_day_sell_before_buy_is_not_oversell():
    trades = [
        at("1", Side.SELL, 1000, "90", DAY2.replace(minute=1)),  # 先賣
        at("2", Side.BUY, 1000, "80", DAY2.replace(minute=5)),  # 後買
    ]
    assert realized_by_trade(trades)[("test", "1")].pnl == D("10000")  # 90 − 80
    assert build_snapshot(DEPOSIT, trades, {}, AFTER).positions == ()


def test_sell_spanning_several_lots():
    trades = [
        at("1", Side.BUY, 1000, "100", DAY1),
        at("2", Side.BUY, 1000, "200", DAY1.replace(minute=31)),
        at("3", Side.BUY, 500, "80", DAY2),
        at("4", Side.SELL, 1500, "120", DAY2),
    ]
    sale = realized_by_trade(trades)[("test", "4")]
    # 第一批 1,000 股（100,000）＋第二批 500 股（100,000）
    assert sale.cost == D("200000")
    assert sale.pnl == D("-20000")
    (p,) = build_snapshot(DEPOSIT, trades, {}, AFTER).positions
    assert (p.quantity, p.avg_cost) == (1000, D("140"))  # 第二批剩 500 股（200）＋今天 500 股（80）
    with pytest.raises(LedgerError, match="帳上只有 2500 股"):
        realized_by_trade([*trades[:3], at("4", Side.SELL, 2600, "120", DAY2)])


def test_buy_price_excludes_fees_and_follows_remaining_lots():
    trades = [
        at("1", Side.BUY, 1000, "100", DAY1, fee="142"),
        at("2", Side.BUY, 1000, "110", DAY1, fee="156"),
        at("3", Side.SELL, 500, "120", DAY2, fee="85", tax="180"),
    ]
    (p,) = build_snapshot(DEPOSIT, trades, {}, AFTER).positions
    # 第一批剩 500 股（價金 50,000、成本 50,071）＋第二批 1,000 股（110,000、110,156）
    assert p.buy_price == D("160000") / D("1500")  # 成交價平均，不含手續費
    assert p.avg_cost == D("160227") / D("1500")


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


def test_period_gain_excludes_deposits_in_between():
    # 總價值 100 萬 → 130 萬，期間又投入 20 萬：真正賺 10 萬；
    # 報酬率用簡單 Dietz：分母 = 期初 100 萬 + 期間投入的一半 10 萬
    gain, pct = period_gain(D("1000000"), D("1000000"), D("1300000"), D("1200000"))
    assert gain == D("100000")
    assert pct == D("100000") / D("1100000") * 100
    assert period_gain(D("1000"), D("1000"), D("1010"), D("1000")) == (D("10"), D("1"))  # 沒有進出時 ÷ 期初
    assert period_gain(D("0"), D("0"), D("500"), D("0")) == (D("500"), None)


def _day(d, deposit, equity):
    return (d, D(deposit), D("0"), D("0"), D(equity))


def test_change_since_previous_day_uses_last_earlier_day_only():
    daily = [
        _day(date(2026, 12, 4), "1000000", "1010000"),
        _day(date(2026, 12, 5), "1000000", "1020000"),
        _day(date(2026, 12, 8), "1000000", "9999999"),  # 今天的紀錄不能當基準
    ]
    gain, pct = change_since_previous_day(daily, date(2026, 12, 8), D("1030200"), D("1000000"))
    assert gain == D("10200")
    assert pct == D("1")
    # 今天中午匯入 5 萬：不算獲利
    gain, _ = change_since_previous_day(daily, date(2026, 12, 8), D("1070000"), D("1050000"))
    assert gain == D("0")


def test_change_since_previous_day_without_history():
    assert change_since_previous_day([], date(2026, 12, 8), D("1"), D("1")) is None
    only_today = [_day(date(2026, 12, 8), "1", "1")]
    assert change_since_previous_day(only_today, date(2026, 12, 8), D("2"), D("1")) is None


def test_rebate_for_month_counts_only_that_month():
    def reb(broker, month, amount):
        return MonthlyRebate(broker, month, D("0"), D("0.72"), D(amount), datetime(2027, 1, 10))

    rebates = [reb("taishin", "2026-11", "5846"), reb("taishin", "2026-12", "2990"), reb("kgi", "2026-12", "10")]
    assert rebate_for_month(rebates, datetime(2026, 12, 8, 14, 0)) == D("3000")
    assert rebate_for_month(rebates, datetime(2027, 2, 1)) == D("0")


# ---- 記帳前歷年明細、記帳前累計損益、各年度損益 ----
HIST = [
    HistoryEvent(date(2024, 3, 1), HistoryKind.DEPOSIT, D("100000")),
    HistoryEvent(date(2024, 6, 1), HistoryKind.REALIZED, D("5000")),
    HistoryEvent(date(2024, 6, 1), HistoryKind.OTHER, D("-20")),  # 同一天合併
    HistoryEvent(date(2025, 2, 1), HistoryKind.WITHDRAW, D("30000")),
    HistoryEvent(date(2025, 5, 1), HistoryKind.REALIZED, D("-8000")),
    HistoryEvent(date(2025, 7, 1), HistoryKind.DIVIDEND, D("1200")),
]


def test_history_points_accumulate_deposit_and_cost_value():
    assert history_points(HIST) == [
        (date(2024, 3, 1), D("100000"), D("100000")),
        (date(2024, 6, 1), D("100000"), D("104980")),
        (date(2025, 2, 1), D("70000"), D("74980")),
        (date(2025, 5, 1), D("70000"), D("66980")),
        (date(2025, 7, 1), D("70000"), D("68180")),
    ]


def test_merge_history_only_uses_points_before_start():
    daily = [(date(2025, 7, 1), D("70000"), D("1"), D("2"), D("69000"))]
    merged = merge_history(history_points(HIST), daily, start=date(2025, 7, 1))
    early = [date(2024, 3, 1), date(2024, 6, 1), date(2025, 2, 1), date(2025, 5, 1)]
    assert [r[0] for r in merged] == [*early, date(2025, 7, 1)]
    assert merged[0][2] is None and merged[0][3] is None  # 記帳前沒有剩餘資金、市值拆分
    assert merged[-1] == daily[0]
    # 還沒有每日紀錄時，全部歷年點都用
    assert len(merge_history(history_points(HIST), [], start=None)) == 5


def test_yearly_gains_sum_to_total_return_and_exclude_deposits():
    rows = merge_history(history_points(HIST), [], start=None)
    today = date(2026, 3, 10)
    equity, deposit = D("90000"), D("80000")  # 2026 年又投入 10,000
    years = yearly_gains(rows, today, equity, deposit)
    assert [y.year for y in years] == [2026, 2025, 2024]
    by = {y.year: y for y in years}
    assert by[2024].gain == D("4980")  # 104,980 − 0 − 100,000
    assert by[2025].gain == D("-6800")  # 68,180 − 104,980 −（−30,000）
    assert by[2026].gain == D("11820")  # 90,000 − 68,180 − 10,000
    assert sum(y.gain for y in years) == equity - deposit
    # 2024 年初 0：從第一次入金（3/1）算起，以入金當下的 100,000 為分母
    assert by[2024].pct == D("4980") / D("100000") * 100
    # 2025：年初 104,980，2/1 提出 30,000（之後還剩 333 天 ÷ 全年 364 天）
    assert by[2025].pct == D("-6800") / (D("104980") + D("-30000") * (D(333) / D(364))) * 100
    assert by[2025].net_flow == D("-30000")


def test_monthly_gains_sum_to_yearly_gain_and_skip_months_without_data():
    rows = merge_history(history_points(HIST), [], start=None)
    today = date(2026, 3, 10)
    equity, deposit = D("90000"), D("80000")
    by_year = {y.year: y.gain for y in yearly_gains(rows, today, equity, deposit)}
    for year in (2024, 2025, 2026):
        months = monthly_gains(rows, year, today, equity, deposit)
        assert sum(m.gain for m in months) == by_year[year]  # 各月加總＝該年度損益
    m2024 = monthly_gains(rows, 2024, today, equity, deposit)
    assert [m.month for m in m2024] == list(range(12, 2, -1))  # 第一個點在 3 月，1、2 月不列
    m2026 = monthly_gains(rows, 2026, today, equity, deposit)
    assert [m.month for m in m2026] == [3, 2, 1]  # 今天在 3 月，之後的月份不列
    assert monthly_gains(rows, 2023, today, equity, deposit) == []
    assert monthly_gains(rows, 2027, today, equity, deposit) == []
    # 2025/2 提出 30,000 不算虧損：當月損益只看總價值扣掉本金進出
    feb = next(m for m in monthly_gains(rows, 2025, today, equity, deposit) if m.month == 2)
    assert feb.net_flow == D("-30000")
    assert feb.gain == feb.end_equity - feb.start_equity - feb.net_flow


def test_monthly_gains_uses_month_end_point_and_today_value():
    rows = [
        (date(2026, 1, 30), D("100"), None, None, D("100")),
        (date(2026, 2, 27), D("150"), None, None, D("170")),  # 2 月入金 50、賺 20
    ]
    feb, jan = monthly_gains(rows, 2026, date(2026, 3, 1), D("170"), D("150"))[1:]
    assert (jan.month, jan.gain, jan.start_equity) == (1, D("0"), D("0"))
    assert (feb.month, feb.gain, feb.net_flow) == (2, D("20"), D("50"))
    (mar,) = monthly_gains(rows, 2026, date(2026, 3, 1), D("165"), D("150"))[:1]
    assert (mar.month, mar.gain) == (3, D("-5"))  # 本月以現在的值計


def test_yearly_gains_ignores_rows_from_today_and_later():
    rows = [(date(2026, 3, 9), D("100"), None, None, D("100")), (date(2026, 3, 10), D("100"), None, None, D("999"))]
    (only,) = yearly_gains(rows, date(2026, 3, 10), D("120"), D("100"))
    assert only.gain == D("20")


def test_prestart_gain_moves_past_profit_from_deposit_to_return_without_touching_cash():
    start = T0.replace(hour=8)
    flows = [
        CashFlow("o1", CashFlowKind.DEPOSIT, D("900000"), start),  # 期初餘額
        CashFlow("opening-x-2330-1", CashFlowKind.DEPOSIT, D("300000"), start),  # 期初持股成本
        CashFlow("later", CashFlowKind.DEPOSIT, D("50000"), start.replace(day=8)),  # 之後才投入，不算期初
    ]
    when, amount = prestart_gain_amount(flows, history_net_deposit=D("990000"))
    assert when == start and amount == D("210000")
    adj = CashFlow("prestart-gain", CashFlowKind.PRESTART_GAIN, amount, when)
    s0 = build_snapshot(flows, [], {}, as_of=datetime(2026, 12, 9))
    s1 = build_snapshot([*flows, adj], [], {}, as_of=datetime(2026, 12, 9))
    assert s1.cash == s0.cash
    assert s1.total_equity == s0.total_equity
    assert s1.net_deposit == s0.net_deposit - amount
    assert s1.total_return == s0.total_return + amount
    assert s1.prestart_gain == amount
    # 期初價值小於歷年本金（記帳前賠錢）時是負數
    assert prestart_gain_amount(flows, D("1300000"))[1] == D("-100000")
    assert prestart_gain_amount([], D("1")) is None


def test_weighted_gain_uses_capital_before_and_after_each_deposit():
    # 年初 100 萬；7/2 再投入 100 萬（之後剩 182 天，全年 364 天，約一半）；年底 230 萬
    start = (date(2026, 1, 1), D("1000000"), D("1000000"))
    mid = [(date(2026, 7, 2), D("2000000"), D("2050000"))]
    end = (date(2026, 12, 31), D("2000000"), D("2300000"))
    gain, pct = weighted_gain(start, mid, end)
    assert gain == D("300000")
    assert pct == D("300000") / (D("1000000") + D("1000000") * D(182) / D(364)) * 100  # 平均資金 150 萬 → 20%
    # 整年沒有進出：以年初資金為分母
    assert weighted_gain(start, [], (date(2026, 12, 31), D("1000000"), D("1100000"))) == (D("100000"), D("10"))
    # 期初 0：從第一筆入金當天算起，等於以入金當下的本金為分母
    first = [(date(2026, 11, 25), D("133000"), D("133000"))]
    g, p = weighted_gain((date(2026, 1, 1), D(0), D(0)), first, (date(2026, 12, 31), D("133000"), D("131003")))
    assert g == D("-1997") and p == D("-1997") / D("133000") * 100
    # 年初入金（期初點當天）也算進平均資金
    jan1 = [(date(2026, 1, 1), D("1500000"), D("1500000"))]
    assert weighted_gain(start, jan1, (date(2026, 12, 31), D("1500000"), D("1500000")))[1] == D(0)


def test_close_gap_days_skips_weekends_and_days_with_after_close_record():
    from mymoney.ledger import close_gap_days

    records = [
        datetime(2026, 12, 1, 20, 0),  # 收盤後有紀錄
        datetime(2026, 12, 2, 10, 0),  # 只有盤中紀錄 → 要補
        datetime(2026, 12, 3, 13, 30),  # 剛好收盤
    ]
    # 12/05、12/06 是週末
    assert close_gap_days(records, date(2026, 12, 1), date(2026, 12, 7)) == [
        date(2026, 12, 2),
        date(2026, 12, 4),
        date(2026, 12, 7),
    ]
    assert close_gap_days(records, date(2026, 12, 8), date(2026, 12, 7)) == []


def test_close_on_uses_latest_close_not_after_day():
    from mymoney.ledger import close_on

    closes = {date(2026, 12, 1): D("100"), date(2026, 12, 3): D("103")}
    assert close_on(closes, date(2026, 12, 3)) == D("103")
    assert close_on(closes, date(2026, 12, 2)) == D("100")  # 當天沒成交沿用前一天
    assert close_on(closes, date(2026, 11, 30)) is None


def test_rebate_receivable_at_only_counts_unpaid_months_up_to_that_time():
    from mymoney.fees import FeeSchedule
    from mymoney.ledger import rebate_receivable_at

    sched = FeeSchedule(discount=D("0.3"), monthly_rebate=True, rebate_day=10)
    t1 = Trade("taishin", "a", "2330", Side.BUY, 1000, D("100"), D("1000"), D(0), datetime(2026, 11, 20, 10))
    t2 = Trade("taishin", "b", "2330", Side.BUY, 1000, D("100"), D("500"), D(0), datetime(2026, 12, 3, 10))

    def fees(_b):
        return sched

    # 12/02：只有 11 月的手續費，12/10 才退 → 待退 1000 × 0.7
    assert rebate_receivable_at([t1, t2], datetime(2026, 12, 2, 13, 30), fees) == D("700")
    # 12/11：11 月已退；12 月（含 12/03 那筆）還沒退
    assert rebate_receivable_at([t1, t2], datetime(2026, 12, 11, 13, 30), fees) == D("350")
