"""依設定建立成交來源。"""

from __future__ import annotations

from collections.abc import Iterable

from mymoney.brokers.base import Closeable, HistorySource, HoldingsSource, PositionSource, TradeSource
from mymoney.config import Settings
from mymoney.models import Trade

KNOWN_BROKERS = ("mock", "taishin", "kgi")


def create_trade_source(name: str, settings: Settings, known_trades: Iterable[Trade] = ()) -> TradeSource:
    match name:
        case "mock":
            from mymoney.brokers.mock import MockBroker

            return MockBroker(settings.fees_for("mock"))
        case "taishin":
            from mymoney.brokers.taishin import TaishinBroker

            return TaishinBroker(
                settings.taishin, settings.fees_for("taishin"), known_trades, settings.trade_poll_seconds
            )
        case "kgi":
            from mymoney.brokers.kgi import KgiBroker

            return KgiBroker(settings.kgi, settings.fees_for("kgi"), settings.trade_poll_seconds)
    raise ValueError(f"未知的券商來源：{name}（可用 {', '.join(KNOWN_BROKERS)}）")


__all__ = [
    "KNOWN_BROKERS",
    "Closeable",
    "HistorySource",
    "HoldingsSource",
    "PositionSource",
    "TradeSource",
    "create_trade_source",
]
