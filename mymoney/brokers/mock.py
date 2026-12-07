"""模擬券商：在 API 開通前用固定的假成交跑通整個流程。成交皆為示範資料，不代表實際交易。"""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime, timedelta
from decimal import Decimal

from mymoney.fees import DEFAULT_FEES, FeeSchedule, estimate_costs
from mymoney.models import Side, Trade


class MockBroker:
    name = "mock"

    def __init__(self, fees: FeeSchedule = DEFAULT_FEES, clock: Callable[[], datetime] = datetime.now) -> None:
        base = clock().replace(hour=9, minute=5, second=0, microsecond=0)
        plan = [
            ("M001", "2330", Side.BUY, 1000, "1000", base),
            ("M002", "2317", Side.BUY, 2000, "200", base + timedelta(minutes=20)),
            ("M003", "2317", Side.SELL, 1000, "205", base + timedelta(hours=2)),
        ]
        day = base.strftime("%Y%m%d")
        self._trades = []
        for tid, symbol, side, qty, price, at in plan:
            fee, tax = estimate_costs(symbol, side, qty, Decimal(price), fees)
            self._trades.append(Trade("mock", f"{day}-{tid}", symbol, side, qty, Decimal(price), fee, tax, at, True))
        self._clock = clock

    def fetch_new_trades(self) -> list[Trade]:
        now = self._clock()
        return [t for t in self._trades if t.traded_at <= now]

    def fetch_holdings(self) -> dict[str, int] | None:
        out: dict[str, int] = {}
        for t in self.fetch_new_trades():
            out[t.symbol] = out.get(t.symbol, 0) + (t.quantity if t.side is Side.BUY else -t.quantity)
        return {s: q for s, q in out.items() if q}
