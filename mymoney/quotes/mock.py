"""模擬報價：價格隨機小幅漂動，示範用，不代表真實行情。"""

from __future__ import annotations

import random
from collections.abc import Callable, Iterable
from datetime import datetime
from decimal import Decimal

from mymoney.models import Quote

_BASE = {"2330": Decimal("1000"), "2317": Decimal("200"), "0050": Decimal("180")}


class MockQuotes:
    name = "mock"

    def __init__(self, seed: int = 0, clock: Callable[[], datetime] = datetime.now) -> None:
        self._prices = dict(_BASE)
        self._rng = random.Random(seed)  # noqa: S311 — 模擬行情，非加密用途
        self._clock = clock

    def fetch_quotes(self, symbols: Iterable[str]) -> dict[str, Quote]:
        now = self._clock()
        out: dict[str, Quote] = {}
        for s in symbols:
            if s not in self._prices:
                continue
            drift = Decimal(str(round(self._rng.uniform(-0.005, 0.005), 4)))
            self._prices[s] = (self._prices[s] * (1 + drift)).quantize(Decimal("0.05"))
            out[s] = Quote(s, self._prices[s], now)
        return out
