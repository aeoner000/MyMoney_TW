"""手動輸入：期初持股、API 開通前的成交、股票股利、本金異動。"""

from __future__ import annotations

import re
import uuid
from datetime import datetime
from decimal import Decimal

from mymoney.fees import FeeSchedule, estimate_costs
from mymoney.models import MANUAL_ID_PREFIX, CashFlow, CashFlowKind, Side, Trade

_SYMBOL = re.compile(r"^[0-9A-Z]{4,6}$")


def make_manual_trade(
    *,
    broker: str,
    symbol: str,
    side: Side,
    quantity: int,
    price: Decimal,
    traded_at: datetime,
    fees: FeeSchedule,
    day_trade: bool = False,
    fee: Decimal | None = None,
    tax: Decimal | None = None,
) -> Trade:
    """fee、tax 給 None 時依費率估算；價格 0 用於股票股利（配股），不收費用。"""
    symbol = symbol.strip().upper()
    if not _SYMBOL.match(symbol):
        raise ValueError(f"股票代號格式不正確：{symbol!r}（例：2330、0050、00679B）")
    if quantity <= 0:
        raise ValueError("股數必須大於 0（一張 = 1000 股）")
    if price < 0:
        raise ValueError("價格不可為負數")
    if (fee is not None and fee < 0) or (tax is not None and tax < 0):
        raise ValueError("手續費與交易稅不可為負數")
    est_fee, est_tax = estimate_costs(symbol, side, quantity, price, fees, day_trade)
    return Trade(
        broker=broker,
        trade_id=f"{MANUAL_ID_PREFIX}{uuid.uuid4().hex}",
        symbol=symbol,
        side=side,
        quantity=quantity,
        price=price,
        fee=est_fee if fee is None else fee,
        tax=est_tax if tax is None else tax,
        traded_at=traded_at,
        fees_estimated=fee is None or tax is None,
    )


def make_cash_flow(kind: CashFlowKind, amount: Decimal, occurred_at: datetime, note: str = "") -> CashFlow:
    if amount <= 0:
        raise ValueError("金額必須大於 0")
    return CashFlow(uuid.uuid4().hex, kind, amount, occurred_at, note.strip())
