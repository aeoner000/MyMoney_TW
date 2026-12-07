"""凱基證券 API 介接（第二優先）。

狀態：Todo。尚未取得凱基官方 SDK 與文件，不猜測其函式名稱。
只讀：不得在此加入下單功能。
"""

from __future__ import annotations

import os
from collections.abc import Iterable
from datetime import datetime

from mymoney.models import Quote, Trade


class KgiBroker:
    name = "kgi"

    def __init__(self) -> None:
        self._api_id = os.environ.get("KGI_API_ID", "")
        if not self._api_id:
            raise RuntimeError("請在 .env 設定 KGI_API_ID")

    def fetch_trades(self, since: datetime | None) -> list[Trade]:
        raise NotImplementedError("凱基成交查詢尚未實作，需先取得官方 SDK 文件")

    def fetch_quotes(self, symbols: Iterable[str]) -> dict[str, Quote]:
        raise NotImplementedError("凱基報價查詢尚未實作，需先取得官方 SDK 文件")
