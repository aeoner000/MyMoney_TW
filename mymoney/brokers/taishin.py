"""台新證券 API 介接（第一優先）。

狀態：Todo。尚未取得台新官方 SDK 與文件，以下只定義要實作的位置，
不猜測 SDK 的函式名稱。取得文件後在此把台新的成交回報與報價轉成 Trade／Quote。
只讀：不得在此加入下單功能。
"""

from __future__ import annotations

import os
from collections.abc import Iterable
from datetime import datetime

from mymoney.models import Quote, Trade


class TaishinBroker:
    name = "taishin"

    def __init__(self) -> None:
        self._api_id = os.environ.get("TAISHIN_API_ID", "")
        self._cert_path = os.environ.get("TAISHIN_CERT_PATH", "")
        if not self._api_id or not self._cert_path:
            raise RuntimeError("請在 .env 設定 TAISHIN_API_ID 與 TAISHIN_CERT_PATH")

    def fetch_trades(self, since: datetime | None) -> list[Trade]:
        # TODO: 登入台新 API → 查詢成交回報 → 轉成 Trade（fee、tax 用券商回報值）
        raise NotImplementedError("台新成交查詢尚未實作，需先取得官方 SDK 文件")

    def fetch_quotes(self, symbols: Iterable[str]) -> dict[str, Quote]:
        # TODO: 訂閱或查詢即時報價 → 轉成 Quote
        raise NotImplementedError("台新報價查詢尚未實作，需先取得官方 SDK 文件")
