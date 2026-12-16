"""證交所「基本市況報導」公開即時報價（上市、上櫃皆可，免帳號）。

網址：https://mis.twse.com.tw/stock/api/getStockInfo.jsp?ex_ch=tse_2330.tw|otc_6488.tw&json=1&delay=0
使用欄位：c 代號、n 名稱、b 五檔買價、z 最新成交價（尚無成交時為 "-"）、y 昨收、d 日期、t 時間。
這是公開網頁服務，不是正式 API：請求太頻繁會被暫時封鎖，更新間隔請維持 5 秒以上。
"""

from __future__ import annotations

import json
import urllib.parse
import urllib.request
from collections.abc import Callable, Iterable
from datetime import datetime
from decimal import Decimal, InvalidOperation
from typing import Any

from mymoney.models import Quote

URL = "https://mis.twse.com.tw/stock/api/getStockInfo.jsp"
BATCH = 40  # 每次查詢的股票數；每檔同時查上市與上櫃，實際 80 個代碼


def _http_get(url: str, timeout: float = 10) -> str:
    # 網址固定由 URL 常數組成（https），不接受外部傳入的 scheme
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})  # noqa: S310
    with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310
        return resp.read().decode("utf-8")


def _price(text: Any) -> Decimal | None:
    s = str(text or "").strip()
    if not s or s == "-":
        return None
    try:
        p = Decimal(s)
    except InvalidOperation:
        return None
    return p if p > 0 else None


def pick_price(item: dict[str, Any]) -> Decimal | None:
    """最佳買價（市值用賣得掉的價格估）；沒有買價時依序改用最新成交價、昨收。

    2026-12-16 實測：盤中 `z` 常常是 "-"（連成交 715 張的 2480 也是），原本「成交價優先」實際上
    大多顯示最佳買價；權證成交稀少時，最後成交價可能比現在的買價高很多。
    """
    best_bid = str(item.get("b") or "").split("_")[0]
    for candidate in (best_bid, item.get("z"), item.get("y")):
        p = _price(candidate)
        if p is not None:
            return p
    return None


def parse_response(body: str, now: datetime) -> dict[str, Quote]:
    out: dict[str, Quote] = {}
    for item in json.loads(body).get("msgArray", []):
        symbol = str(item.get("c") or "").strip()
        price = pick_price(item)
        if not symbol or price is None:
            continue
        try:
            quoted_at = datetime.strptime(f"{item.get('d', '')}{item.get('t', '')}", "%Y%m%d%H:%M:%S")
        except ValueError:
            quoted_at = now
        # 交易所時間可能因本機時鐘誤差略晚於本機時間，取較早者，避免被當成未來報價
        out[symbol] = Quote(symbol, price, min(quoted_at, now), str(item.get("n") or ""))
    return out


class TwseMisQuotes:
    name = "twse"

    def __init__(
        self,
        http_get: Callable[[str], str] = _http_get,
        clock: Callable[[], datetime] = datetime.now,
    ) -> None:
        self._http_get = http_get
        self._clock = clock

    def fetch_quotes(self, symbols: Iterable[str]) -> dict[str, Quote]:
        wanted = sorted({s.strip() for s in symbols if s.strip()})
        out: dict[str, Quote] = {}
        for i in range(0, len(wanted), BATCH):
            chunk = wanted[i : i + BATCH]
            ex_ch = "|".join(f"{m}_{s}.tw" for s in chunk for m in ("tse", "otc"))
            url = f"{URL}?{urllib.parse.urlencode({'ex_ch': ex_ch, 'json': 1, 'delay': 0}, safe='|_.')}"
            out.update(parse_response(self._http_get(url), self._clock()))
        return out
