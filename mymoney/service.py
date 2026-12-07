"""同步流程：從券商拉成交寫入資料庫 → 取報價 → 算出本金價值並記錄。"""

from __future__ import annotations

from datetime import datetime

from mymoney.brokers.base import BrokerClient
from mymoney.ledger import build_snapshot
from mymoney.models import PortfolioSnapshot
from mymoney.storage import Storage


def refresh(broker: BrokerClient, storage: Storage, now: datetime | None = None) -> tuple[int, PortfolioSnapshot]:
    """執行一次同步；回傳（新增成交筆數, 最新快照）。可重複呼叫，成交不會重複寫入。"""
    started = now or datetime.now()
    new_count = storage.add_trades(
        broker.fetch_trades(since=storage.latest_trade_time(broker.name)), recorded_at=started
    )
    trades = storage.list_trades()
    cash_flows = storage.list_cash_flows()
    held = build_snapshot(cash_flows, trades, {}, started).positions
    quotes = broker.fetch_quotes(p.symbol for p in held)
    # 快照時間取在報價之後，剛抓到的報價才不會被當成「未來資料」排除
    as_of = now or datetime.now()
    snapshot = build_snapshot(cash_flows, trades, quotes, as_of)
    storage.save_snapshot(snapshot)
    return new_count, snapshot
