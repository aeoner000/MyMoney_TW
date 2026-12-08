"""歷史收盤價：證交所（上市）與櫃買中心（上櫃）的「個股日成交資訊」，一次取一個月，免帳號。

用來補「沒開程式的日子」的收盤總價值（估計值）。2026-12-08 實測：
- 上市：https://www.twse.com.tw/rwd/zh/afterTrading/STOCK_DAY?date=20261201&stockNo=2330&response=json
  回傳 stat="OK"、data 每列 [民國日期 115/12/01, 成交股數, 成交金額, 開盤, 最高, 最低, 收盤, ...]；
  查不到（例如上櫃股）時 stat 為「很抱歉，沒有符合條件的資料!」。
- 上櫃：https://www.tpex.org.tw/www/zh-tw/afterTrading/tradingStock?code=6488&date=2026/12/01&response=json
  回傳 tables[0].data，每列同樣是 [民國日期, 成交張數, 成交仟元, 開盤, 最高, 最低, 收盤, ...]。
非交易日不會出現在資料裡；當天沒有成交時收盤價為 "--"。
這些是公開網頁服務，不是正式 API：請求太頻繁會被暫時封鎖，所以每次請求至少間隔 MIN_INTERVAL 秒。
"""

from __future__ import annotations

import json
import time
import urllib.parse
from collections.abc import Callable
from datetime import date
from decimal import Decimal, InvalidOperation
from typing import Any, Protocol

from mymoney.quotes.twse import _http_get

TWSE_URL = "https://www.twse.com.tw/rwd/zh/afterTrading/STOCK_DAY"
TPEX_URL = "https://www.tpex.org.tw/www/zh-tw/afterTrading/tradingStock"
MIN_INTERVAL = 2.5  # 秒；證交所建議每 5 秒不超過 3 次
CLOSE_COLUMN = 6  # 兩邊的資料列第 7 欄都是收盤價


class CloseSource(Protocol):
    name: str

    def fetch_month(self, symbol: str, year: int, month: int) -> dict[date, Decimal]:
        """回傳該月每個交易日的收盤價；查不到這檔股票回傳空字典。網路錯誤時拋出例外。"""
        ...


def roc_date(text: str) -> date | None:
    """民國日期 115/12/01 → 2026-12-01；格式不對回傳 None。"""
    parts = str(text).strip().split("/")
    if len(parts) != 3:
        return None
    try:
        y, m, d = (int(p) for p in parts)
        return date(y + 1911, m, d)
    except ValueError:
        return None


def _close(text: Any) -> Decimal | None:
    s = str(text or "").replace(",", "").strip()
    try:
        p = Decimal(s)
    except InvalidOperation:  # 當天沒有成交："--"
        return None
    return p if p > 0 else None


def _rows_to_closes(rows: Any) -> dict[date, Decimal]:
    out: dict[date, Decimal] = {}
    for row in rows or []:
        if not isinstance(row, list) or len(row) <= CLOSE_COLUMN:
            continue
        day, price = roc_date(row[0]), _close(row[CLOSE_COLUMN])
        if day is not None and price is not None:
            out[day] = price
    return out


def parse_twse_month(body: str) -> dict[date, Decimal]:
    data = json.loads(body)
    if str(data.get("stat", "")).upper() != "OK":
        return {}
    return _rows_to_closes(data.get("data"))


def parse_tpex_month(body: str) -> dict[date, Decimal]:
    data = json.loads(body)
    tables = data.get("tables") or []
    return _rows_to_closes(tables[0].get("data")) if tables else {}


class TwHistoryCloses:
    """先查上市，查不到再查上櫃。不快取：當月資料每天都會增加，由呼叫端決定要查哪些月份。"""

    name = "twse_history"

    def __init__(
        self,
        http_get: Callable[[str], str] = _http_get,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
        min_interval: float = MIN_INTERVAL,
    ) -> None:
        self._http_get = http_get
        self._sleep = sleep
        self._clock = clock
        self._min_interval = min_interval
        self._last: float | None = None

    def _get(self, url: str) -> str:
        if self._last is not None:
            wait = self._min_interval - (self._clock() - self._last)
            if wait > 0:
                self._sleep(wait)
        try:
            return self._http_get(url)
        finally:
            self._last = self._clock()

    def fetch_month(self, symbol: str, year: int, month: int) -> dict[date, Decimal]:
        q = urllib.parse.urlencode({"date": f"{year:04d}{month:02d}01", "stockNo": symbol, "response": "json"})
        closes = parse_twse_month(self._get(f"{TWSE_URL}?{q}"))
        if not closes:
            q = urllib.parse.urlencode({"code": symbol, "date": f"{year:04d}/{month:02d}/01", "response": "json"})
            closes = parse_tpex_month(self._get(f"{TPEX_URL}?{q}"))
        return closes
