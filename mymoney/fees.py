"""手續費與證交稅估算。

券商 API 的成交資料不一定附手續費與稅，這時用這裡的規則估算，並把成交標成「估算」。
實際金額以券商對帳單為準。費率可由設定調整（見 docs/SETUP.md）。
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import ROUND_DOWN, Decimal

from mymoney.models import Side

_ONE = Decimal(1)


@dataclass(frozen=True, slots=True)
class FeeSchedule:
    fee_rate: Decimal = Decimal("0.001425")  # 法定手續費上限
    discount: Decimal = _ONE  # 手續費折扣，例如 6 折填 0.6
    # False＝日扣：成交時就收折扣後手續費。
    # True＝月退：成交時記全額手續費，隔月 rebate_day 日把「當月手續費合計 ×（1 − 折扣）」退回
    monthly_rebate: bool = False
    rebate_day: int = 10
    min_fee: Decimal = Decimal(20)  # 整股最低手續費
    min_fee_odd: Decimal = _ONE  # 零股最低手續費（各券商不同）
    stock_tax: Decimal = Decimal("0.003")  # 股票賣出證交稅
    day_trade_tax: Decimal = Decimal("0.0015")  # 現股當沖賣出證交稅（減半）
    etf_tax: Decimal = Decimal("0.001")  # ETF 賣出證交稅
    bond_etf_tax: Decimal = Decimal(0)  # 債券 ETF（代號結尾 B）賣出證交稅


DEFAULT_FEES = FeeSchedule()  # FeeSchedule 不可變，可安全當預設值


def _floor(v: Decimal) -> Decimal:
    return v.quantize(_ONE, rounding=ROUND_DOWN)


def _fee(amount: Decimal, quantity: int, s: FeeSchedule, discount: Decimal) -> Decimal:
    if amount <= 0:
        return Decimal(0)
    minimum = s.min_fee_odd if quantity < 1000 else s.min_fee
    return max(minimum, _floor(amount * s.fee_rate * discount))


def estimate_fee(amount: Decimal, quantity: int, s: FeeSchedule) -> Decimal:
    """成交當下實際被扣的手續費：成交金額 × 費率 ×（日扣才乘折扣），元以下捨去，不低於最低手續費。"""
    return _fee(amount, quantity, s, _ONE if s.monthly_rebate else s.discount)


def rebate_rate(s: FeeSchedule) -> Decimal:
    """月退比例：折扣 0.3 → 退 0.7。"""
    return _ONE - s.discount


def rebate_amount(fee_total: Decimal, s: FeeSchedule) -> Decimal:
    """月退金額 = 當月記錄的手續費合計 × 退回比例，元以下捨去。"""
    return _floor(fee_total * rebate_rate(s))


def tax_rate(symbol: str, s: FeeSchedule, day_trade: bool = False) -> Decimal:
    if symbol.startswith("00"):
        return s.bond_etf_tax if symbol.upper().endswith("B") else s.etf_tax
    return s.day_trade_tax if day_trade else s.stock_tax


def estimate_tax(symbol: str, side: Side, amount: Decimal, s: FeeSchedule, day_trade: bool = False) -> Decimal:
    """證交稅只在賣出時收，元以下捨去。"""
    if side is Side.BUY or amount <= 0:
        return Decimal(0)
    return _floor(amount * tax_rate(symbol, s, day_trade))


def estimate_costs(
    symbol: str, side: Side, quantity: int, price: Decimal, s: FeeSchedule, day_trade: bool = False
) -> tuple[Decimal, Decimal]:
    amount = price * quantity
    return estimate_fee(amount, quantity, s), estimate_tax(symbol, side, amount, s, day_trade)
