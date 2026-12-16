"""券商報價優先、備援來源補缺的報價來源。

券商的報價要登入後才能查，所以不自己登入，而是每次向同步流程借目前登入中的券商連線
（重新登入後會換成新的連線）。券商沒登入、查詢失敗或查不到的股票，改用備援來源（證交所）。
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from typing import Any

from mymoney.models import Quote
from mymoney.quotes.base import QuoteSource

LABELS = {"taishin": "台新", "twse": "證交所"}


class BrokerQuotes:
    def __init__(self, broker: str, find_broker: Callable[[str], Any], fallback: QuoteSource) -> None:
        self.name = broker
        self._find_broker = find_broker
        self.fallback = fallback
        self.warnings: list[str] = []  # 最近一次查詢的提示（券商失敗改用備援），給畫面顯示

    def fetch_quotes(self, symbols: Iterable[str]) -> dict[str, Quote]:
        wanted = sorted({s.strip() for s in symbols if s.strip()})
        self.warnings = []
        label = LABELS.get(self.name, self.name)
        backup = LABELS.get(self.fallback.name, self.fallback.name)
        out: dict[str, Quote] = {}
        broker_error: str | None = None
        source = self._find_broker(self.name)
        fetch = getattr(source, "fetch_quotes", None)
        if fetch is not None and wanted:
            try:
                out = {s: q for s, q in fetch(wanted).items() if s in wanted}
            except Exception as e:  # noqa: BLE001 — 券商報價失敗就改用備援，不中斷同步
                broker_error = str(e) or type(e).__name__
        missing = [s for s in wanted if s not in out]
        if not missing:
            return out
        try:
            out.update(self.fallback.fetch_quotes(missing))
        except Exception as e:
            if broker_error is not None:
                raise RuntimeError(f"{label}：{broker_error}；{backup}：{e}") from e
            if not out:
                raise
            self.warnings.append(f"{len(missing)} 檔{label}查不到，{backup}報價也失敗：{e}")
            return out
        if broker_error is not None:
            self.warnings.append(f"{label}報價失敗，改用{backup}：{broker_error}")
        return out
