"""手續費與證交稅估算測試。費率為法定值；折扣數字為示範用，不代表實際簽約條件。"""

from decimal import Decimal

from mymoney.fees import FeeSchedule, estimate_costs, estimate_fee, tax_rate
from mymoney.models import Side

D = Decimal
FULL = FeeSchedule()


def test_fee_floor_and_minimum():
    assert estimate_fee(D("100000"), 1000, FULL) == D("142")  # 142.5 → 142
    assert estimate_fee(D("10000"), 1000, FULL) == D("20")  # 14.25 低於最低 20
    assert estimate_fee(D("500"), 5, FULL) == D("1")  # 零股最低 1 元
    assert estimate_fee(D("0"), 100, FULL) == D("0")  # 配股不收費


def test_fee_discount():
    assert estimate_fee(D("1000000"), 1000, FeeSchedule(discount=D("0.6"))) == D("855")


def test_tax_rates_by_product():
    assert tax_rate("2330", FULL) == D("0.003")
    assert tax_rate("2330", FULL, day_trade=True) == D("0.0015")
    assert tax_rate("0050", FULL) == D("0.001")
    assert tax_rate("00679B", FULL) == D("0")


def test_costs_buy_has_no_tax_sell_has_tax():
    assert estimate_costs("2330", Side.BUY, 1000, D("1000"), FULL) == (D("1425"), D("0"))
    assert estimate_costs("2330", Side.SELL, 1000, D("1000"), FULL) == (D("1425"), D("3000"))


def test_monthly_rebate_records_full_fee():
    monthly = FeeSchedule(discount=D("0.3"), monthly_rebate=True)
    assert estimate_fee(D("1000000"), 1000, monthly) == D("1425")  # 成交時記全額
    assert estimate_fee(D("1000000"), 1000, FeeSchedule(discount=D("0.6"))) == D("855")  # 日扣直接打折


def test_rebate_amount_is_fee_total_times_rate_floored():
    from mymoney.fees import rebate_amount, rebate_rate

    s = FeeSchedule(discount=D("0.3"), monthly_rebate=True)
    assert rebate_rate(s) == D("0.7")
    assert rebate_amount(D("1445"), s) == D("1011")  # 1011.5 捨去
