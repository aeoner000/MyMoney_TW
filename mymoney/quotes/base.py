"""報價來源的共同介面。"""

from __future__ import annotations

from collections.abc import Iterable
from typing import Protocol

from mymoney.models import Quote


class QuoteSource(Protocol):
    name: str

    def fetch_quotes(self, symbols: Iterable[str]) -> dict[str, Quote]:
        """回傳各股票最新報價；查不到的股票不放進結果。網路錯誤時拋出例外。"""
        ...
