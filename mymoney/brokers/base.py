"""成交來源的共同介面。只讀：查成交與庫存，不提供任何下單、改單、刪單功能。"""

from __future__ import annotations

from datetime import date
from typing import Protocol, runtime_checkable

from mymoney.models import BrokerPosition, Trade


@runtime_checkable
class TradeSource(Protocol):
    name: str

    def fetch_new_trades(self) -> list[Trade]:
        """回傳目前能取得的成交（可以含已回傳過的；寫入時依成交序號去重）。"""
        ...


@runtime_checkable
class HoldingsSource(Protocol):
    """可選：能查券商庫存的來源，用來和帳本對帳。"""

    def fetch_holdings(self) -> dict[str, int] | None:
        """回傳 {股票代號: 現股股數}；暫時查不到時回傳 None。"""
        ...


@runtime_checkable
class PositionSource(Protocol):
    """可選：能查券商庫存成本的來源，用來對帳及匯入期初持股。有實作時優先於 HoldingsSource。"""

    def fetch_positions(self) -> list[BrokerPosition] | None:
        """回傳現股庫存（含成本）；暫時查不到時回傳 None。"""
        ...


@runtime_checkable
class HistorySource(Protocol):
    """可選：能查過去交易日對帳單的來源，用來補回沒開程式的日子，並以實際手續費、稅定稿。"""

    def fetch_history(self, start: date, end: date) -> list[Trade]:
        """回傳 start～end（含）每一筆現股成交；成交序號必須穩定，重查結果相同。"""
        ...


@runtime_checkable
class Closeable(Protocol):
    def close(self) -> None: ...
