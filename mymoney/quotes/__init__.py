"""報價來源：依設定建立。"""

from __future__ import annotations

from mymoney.quotes.base import QuoteSource


def create_quote_source(name: str) -> QuoteSource:
    match name:
        case "twse":
            from mymoney.quotes.twse import TwseMisQuotes

            return TwseMisQuotes()
        case "mock":
            from mymoney.quotes.mock import MockQuotes

            return MockQuotes()
    raise ValueError(f"未知的報價來源：{name}（可用 twse、mock）")


__all__ = ["QuoteSource", "create_quote_source"]
