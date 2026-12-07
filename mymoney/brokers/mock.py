"""模擬券商：在取得真實 API 前，用固定成交與隨機漂動的報價測試整個流程。

成交與價格皆為示範用假資料，不代表任何實際交易。
"""

from __future__ import annotations

import random
from collections.abc import Callable, Iterable
from datetime import datetime, timedelta
from decimal import ROUND_DOWN, ROUND_HALF_UP, Decimal

from mymoney.models import Quote, Side, Trade

_FEE_RATE = Decimal("0.001425")  # 示範用一般手續費率，未含折扣
_TAX_RATE = Decimal("0.003")  # 示範用現股賣出證交稅率


def _fee(amount: Decimal) -> Decimal:
    return max(Decimal(20), (amount * _FEE_RATE).quantize(Decimal(1), ROUND_HALF_UP))


def _tax(amount: Decimal) -> Decimal:
    return (amount * _TAX_RATE).quantize(Decimal(1), ROUND_DOWN)


def _trade(trade_id: str, symbol: str, side: Side, qty: int, price: str, at: datetime) -> Trade:
    p = Decimal(price)
    amount = p * qty
    return Trade(
        broker="mock", trade_id=trade_id, symbol=symbol, side=side, quantity=qty, price=p,
        fee=_fee(amount), tax=_tax(amount) if side is Side.SELL else Decimal(0), traded_at=at,
    )


class MockBroker:
    name = "mock"

    def __init__(
        self, now: datetime | None = None, seed: int = 0, clock: Callable[[], datetime] = datetime.now
    ) -> None:
        self._clock = clock
        base = (now or clock()).replace(hour=9, minute=5, second=0, microsecond=0)
        self._trades = [
            _trade("M001", "2330", Side.BUY, 1000, "1000", base),
            _trade("M002", "2317", Side.BUY, 2000, "200", base + timedelta(minutes=20)),
            _trade("M003", "2317", Side.SELL, 1000, "205", base + timedelta(hours=2)),
        ]
        self._prices = {"2330": Decimal("1000"), "2317": Decimal("200")}
        self._rng = random.Random(seed)

    def fetch_trades(self, since: datetime | None) -> list[Trade]:
        return [t for t in self._trades if since is None or t.traded_at >= since]

    def fetch_quotes(self, symbols: Iterable[str]) -> dict[str, Quote]:
        now = self._clock()
        out: dict[str, Quote] = {}
        for s in symbols:
            if s not in self._prices:
                continue
            drift = Decimal(str(round(self._rng.uniform(-0.005, 0.005), 4)))
            self._prices[s] = (self._prices[s] * (1 + drift)).quantize(Decimal("0.05"))
            out[s] = Quote(symbol=s, price=self._prices[s], quoted_at=now)
        return out
