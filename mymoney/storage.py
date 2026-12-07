"""SQLite 儲存：入金、成交、本金價值歷史。金額以文字存 Decimal，避免浮點誤差。"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterable
from datetime import datetime
from decimal import Decimal
from pathlib import Path

from mymoney.models import CashFlow, CashFlowKind, PortfolioSnapshot, Side, Trade

_SCHEMA = """
CREATE TABLE IF NOT EXISTS trades (
    broker      TEXT NOT NULL,
    trade_id    TEXT NOT NULL,
    symbol      TEXT NOT NULL,
    side        TEXT NOT NULL CHECK (side IN ('BUY', 'SELL')),
    quantity    INTEGER NOT NULL CHECK (quantity > 0),
    price       TEXT NOT NULL,
    fee         TEXT NOT NULL,
    tax         TEXT NOT NULL,
    traded_at   TEXT NOT NULL,
    recorded_at TEXT NOT NULL,
    PRIMARY KEY (broker, trade_id)
);
CREATE TABLE IF NOT EXISTS cash_flows (
    flow_id     TEXT PRIMARY KEY,
    kind        TEXT NOT NULL CHECK (kind IN ('DEPOSIT', 'WITHDRAW')),
    amount      TEXT NOT NULL,
    occurred_at TEXT NOT NULL,
    note        TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS equity_history (
    as_of        TEXT PRIMARY KEY,
    net_deposit  TEXT NOT NULL,
    cash         TEXT NOT NULL,
    market_value TEXT NOT NULL,
    total_equity TEXT NOT NULL
);
"""


class Storage:
    def __init__(self, db_path: str | Path) -> None:
        if str(db_path) != ":memory:":
            Path(db_path).parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(db_path), check_same_thread=False)
        self._conn.executescript(_SCHEMA)

    def close(self) -> None:
        self._conn.close()

    # ---- 成交 ----
    def add_trades(self, trades: Iterable[Trade], recorded_at: datetime) -> int:
        """寫入成交；同一券商同一成交序號只寫一次（冪等）。回傳新增筆數。"""
        before = self._conn.total_changes
        with self._conn:
            self._conn.executemany(
                "INSERT OR IGNORE INTO trades VALUES (?,?,?,?,?,?,?,?,?,?)",
                [
                    (
                        t.broker, t.trade_id, t.symbol, t.side.value, t.quantity,
                        str(t.price), str(t.fee), str(t.tax),
                        t.traded_at.isoformat(), recorded_at.isoformat(),
                    )
                    for t in trades
                ],
            )
        return self._conn.total_changes - before

    def list_trades(self) -> list[Trade]:
        rows = self._conn.execute(
            "SELECT broker, trade_id, symbol, side, quantity, price, fee, tax, traded_at "
            "FROM trades ORDER BY traded_at, broker, trade_id"
        ).fetchall()
        return [
            Trade(
                broker=r[0], trade_id=r[1], symbol=r[2], side=Side(r[3]), quantity=r[4],
                price=Decimal(r[5]), fee=Decimal(r[6]), tax=Decimal(r[7]),
                traded_at=datetime.fromisoformat(r[8]),
            )
            for r in rows
        ]

    def latest_trade_time(self, broker: str) -> datetime | None:
        row = self._conn.execute(
            "SELECT MAX(traded_at) FROM trades WHERE broker = ?", (broker,)
        ).fetchone()
        return datetime.fromisoformat(row[0]) if row and row[0] else None

    # ---- 入金／出金 ----
    def add_cash_flow(self, flow: CashFlow) -> bool:
        if flow.amount <= 0:
            raise ValueError("金額必須為正數，方向由 DEPOSIT／WITHDRAW 決定")
        with self._conn:
            cur = self._conn.execute(
                "INSERT OR IGNORE INTO cash_flows VALUES (?,?,?,?,?)",
                (flow.flow_id, flow.kind.value, str(flow.amount),
                 flow.occurred_at.isoformat(), flow.note),
            )
        return cur.rowcount == 1

    def list_cash_flows(self) -> list[CashFlow]:
        rows = self._conn.execute(
            "SELECT flow_id, kind, amount, occurred_at, note FROM cash_flows ORDER BY occurred_at"
        ).fetchall()
        return [
            CashFlow(
                flow_id=r[0], kind=CashFlowKind(r[1]), amount=Decimal(r[2]),
                occurred_at=datetime.fromisoformat(r[3]), note=r[4],
            )
            for r in rows
        ]

    # ---- 本金價值歷史 ----
    def save_snapshot(self, s: PortfolioSnapshot) -> None:
        with self._conn:
            self._conn.execute(
                "INSERT OR REPLACE INTO equity_history VALUES (?,?,?,?,?)",
                (s.as_of.isoformat(), str(s.net_deposit), str(s.cash),
                 str(s.market_value), str(s.total_equity)),
            )

    def equity_history(self) -> list[tuple[datetime, Decimal, Decimal, Decimal, Decimal]]:
        rows = self._conn.execute(
            "SELECT as_of, net_deposit, cash, market_value, total_equity "
            "FROM equity_history ORDER BY as_of"
        ).fetchall()
        return [
            (datetime.fromisoformat(r[0]), Decimal(r[1]), Decimal(r[2]), Decimal(r[3]), Decimal(r[4]))
            for r in rows
        ]
