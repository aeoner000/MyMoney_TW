"""同步一次就結束：向券商查成交、用對帳單補齊沒定稿的日子、查庫存對帳、記一筆本金價值，
並用歷史收盤價補上沒開程式那幾天的收盤總價值。

不用開儀表板；可交給 Windows「工作排程器」每天收盤後執行（設定方式見 docs/SETUP.md 第 7 節）。
只讀查詢，不會下單。輸出不含帳號、密碼。

    uv run python scripts/sync_once.py
"""

from __future__ import annotations

import contextlib
import gc
import io
import os
import sys
import time
from collections.abc import Iterator
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from mymoney.config import ConfigError, load_settings
from mymoney.service import Tracker
from mymoney.storage import Storage


@contextlib.contextmanager
def quiet() -> Iterator[None]:
    """券商 SDK 會印很多訊息（含身分證字號、憑證簽章），凱基的元件還會繞過 Python 直接寫到主控台，
    所以連作業系統層級的標準輸出一起暫時導到 NUL。"""
    sys.stdout.flush()
    saved = os.dup(1)
    with open(os.devnull, "w") as null:
        os.dup2(null.fileno(), 1)
        try:
            with contextlib.redirect_stdout(io.StringIO()):
                yield
        finally:
            sys.stdout.flush()
            os.dup2(saved, 1)
            os.close(saved)


def main() -> int:
    try:
        settings = load_settings()
    except ConfigError as e:
        print(f".env 設定有誤：{e}")
        return 2
    storage = Storage(settings.db_path)
    with quiet():
        tracker = Tracker.from_settings(settings, storage)
        try:
            r = tracker.refresh(force=True)
        finally:
            tracker.close()
            del tracker  # 券商物件釋放時也會印訊息，在靜音期間就先釋放
            gc.collect()
            time.sleep(1)  # 等凱基背景連線結束（它結束時也會印訊息）
    storage.close()

    print(f"同步時間：{r.as_of:%Y-%m-%d %H:%M:%S}")
    for f in r.finalized:
        print(f"  {f.broker}：用對帳單補齊 {f.start}～{f.end}，成交 {f.trades} 筆")
    print(f"  新增今日成交：{len(r.new_trades)} 筆")
    if r.closes_filled:
        days = "、".join(f"{d:%m/%d}" for d in r.closes_filled)
        print(f"  用歷史收盤價補上收盤總價值（估計）：{days}")
    for t in r.opening_imported:
        print(f"  自動匯入期初持股：{t.broker} {t.symbol} {t.quantity:,} 股")
    for w in r.warnings:
        print(f"  警告：{w}")
    if r.ledger_error:
        print(f"  帳本錯誤：{r.ledger_error}")
    for d in r.holdings_diffs:
        print(f"  對帳不一致：{d.broker} {d.symbol} 帳本 {d.ledger_qty} 股、券商 {d.broker_qty} 股")
    for p in r.pending_rebates:
        amount = f"{p.fee_total:,.0f} × {p.rate} = {p.amount:,.0f}"
        print(f"  待退折讓：{p.broker} {p.month} 手續費 {amount}，{p.pay_at:%m/%d} 退回")
    if r.snapshot is not None:
        s = r.snapshot
        print(f"  本金價值 {s.total_equity:,.0f}　剩餘資金 {s.cash:,.0f}　持股市值 {s.market_value:,.0f}")
    # 券商物件在程式結束時還會印訊息（直接寫到主控台）；摘要印完後就把輸出導到 NUL，不讓它進到紀錄檔
    sys.stdout.flush()
    os.dup2(os.open(os.devnull, os.O_WRONLY), 1)
    return 1 if r.ledger_error or r.warnings else 0


if __name__ == "__main__":
    raise SystemExit(main())
