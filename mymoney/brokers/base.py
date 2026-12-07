"""券商來源的共同介面。只讀：查成交與報價，不提供下單。"""

from __future__ import annotations

from collections.abc import Iterable
from datetime import datetime
from typing import Protocol

from mymoney.models import Quote, Trade


class BrokerClient(Protocol):
    name: str

    def fetch_trades(self, since: datetime | None) -> list[Trade]:
        """回傳 since 之後（含）的成交；since 為 None 時回傳券商可提供的全部當日成交。"""
        ...

    def fetch_quotes(self, symbols: Iterable[str]) -> dict[str, Quote]:
        """回傳各股票最新報價；查不到的股票不放進結果。"""
        ...
