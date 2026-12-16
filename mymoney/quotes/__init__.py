"""報價來源：依設定建立。"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from mymoney.quotes.base import QuoteSource


def create_quote_source(name: str, find_broker: Callable[[str], Any] = lambda _name: None) -> QuoteSource:
    """find_broker：依券商名稱取得目前登入中的券商連線（券商報價用）；找不到回傳 None。"""
    match name:
        case "taishin":
            from mymoney.quotes.broker import BrokerQuotes
            from mymoney.quotes.twse import TwseMisQuotes

            return BrokerQuotes("taishin", find_broker, TwseMisQuotes())
        case "twse":
            from mymoney.quotes.twse import TwseMisQuotes

            return TwseMisQuotes()
        case "mock":
            from mymoney.quotes.mock import MockQuotes

            return MockQuotes()
    raise ValueError(f"未知的報價來源：{name}（可用 taishin、twse、mock）")


__all__ = ["QuoteSource", "create_quote_source"]
