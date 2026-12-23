"""SQLite 儲存：本金異動、成交、本金價值歷史。

金額以文字存 Decimal，避免浮點誤差。資料表版本記在 PRAGMA user_version，
改資料表時在 _MIGRATIONS 加一步，舊資料庫開啟時會自動升級。
"""

from __future__ import annotations

import sqlite3
import threading
from collections.abc import Iterable
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path

from mymoney.models import (
    MANUAL_ID_PREFIX,
    OPENING_ID_PREFIX,
    PRESTART_GAIN_ID,
    CashFlow,
    CashFlowKind,
    HistoryEvent,
    HistoryKind,
    PortfolioSnapshot,
    Side,
    Trade,
    opening_flow_id,
)

_BASE_SCHEMA = """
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
    kind        TEXT NOT NULL,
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

# 第 N 個元素把資料庫從版本 N 升到 N+1；每步是一組在同一個交易內執行的 SQL
_MIGRATIONS: list[list[str]] = [
    # v0 → v1：成交加「手續費是否為估算」；本金異動拿掉只允許入金／出金的限制（加入股利）
    [
        "ALTER TABLE trades ADD COLUMN fees_estimated INTEGER NOT NULL DEFAULT 0",
        "ALTER TABLE cash_flows RENAME TO cash_flows_v0",
        """CREATE TABLE cash_flows (
            flow_id     TEXT PRIMARY KEY,
            kind        TEXT NOT NULL CHECK (kind IN ('DEPOSIT', 'WITHDRAW', 'DIVIDEND')),
            amount      TEXT NOT NULL,
            occurred_at TEXT NOT NULL,
            note        TEXT NOT NULL DEFAULT ''
        )""",
        "INSERT INTO cash_flows SELECT flow_id, kind, amount, occurred_at, note FROM cash_flows_v0",
        "DROP TABLE cash_flows_v0",
    ],
    # v1 → v2：本金異動加「手續費退佣」FEE_REBATE
    [
        "ALTER TABLE cash_flows RENAME TO cash_flows_v1",
        """CREATE TABLE cash_flows (
            flow_id     TEXT PRIMARY KEY,
            kind        TEXT NOT NULL CHECK (kind IN ('DEPOSIT', 'WITHDRAW', 'DIVIDEND', 'FEE_REBATE')),
            amount      TEXT NOT NULL,
            occurred_at TEXT NOT NULL,
            note        TEXT NOT NULL DEFAULT ''
        )""",
        "INSERT INTO cash_flows SELECT flow_id, kind, amount, occurred_at, note FROM cash_flows_v1",
        "DROP TABLE cash_flows_v1",
    ],
    # v2 → v3：記錄各券商已用對帳單定稿到哪一天
    [
        """CREATE TABLE sync_state (
            broker            TEXT PRIMARY KEY,
            finalized_through TEXT NOT NULL
        )""",
    ],
    # v3 → v4：開始記帳前已付、折讓還沒退回的月份手續費（月退制券商，從對帳單查得）
    [
        """CREATE TABLE prestart_fees (
            broker    TEXT NOT NULL,
            month     TEXT NOT NULL,
            fee_total TEXT NOT NULL,
            PRIMARY KEY (broker, month)
        )""",
    ],
    # v4 → v5：本金異動加「記帳前累計損益」PRESTART_GAIN；新增記帳前歷年明細
    [
        "ALTER TABLE cash_flows RENAME TO cash_flows_v4",
        """CREATE TABLE cash_flows (
            flow_id     TEXT PRIMARY KEY,
            kind        TEXT NOT NULL CHECK (kind IN ('DEPOSIT', 'WITHDRAW', 'DIVIDEND', 'FEE_REBATE',
                                                      'PRESTART_GAIN')),
            amount      TEXT NOT NULL,
            occurred_at TEXT NOT NULL,
            note        TEXT NOT NULL DEFAULT ''
        )""",
        "INSERT INTO cash_flows SELECT flow_id, kind, amount, occurred_at, note FROM cash_flows_v4",
        "DROP TABLE cash_flows_v4",
        """CREATE TABLE history_events (
            seq    INTEGER PRIMARY KEY,
            day    TEXT NOT NULL,
            kind   TEXT NOT NULL CHECK (kind IN ('DEPOSIT', 'WITHDRAW', 'REALIZED', 'DIVIDEND', 'REBATE',
                                                 'INTEREST', 'OTHER')),
            amount TEXT NOT NULL,
            note   TEXT NOT NULL DEFAULT ''
        )""",
    ],
    # v5 → v6：本金價值歷史標記來源（live 即時、close_est 用歷史收盤價補的估計值）；新增簡單的狀態表
    [
        "ALTER TABLE equity_history ADD COLUMN source TEXT NOT NULL DEFAULT 'live'"
        " CHECK (source IN ('live', 'close_est'))",
        """CREATE TABLE app_state (
            key   TEXT PRIMARY KEY,
            value TEXT NOT NULL
        )""",
    ],
    # v6 → v7：記住查到的股名，賣光後不再查報價的股票也能顯示
    [
        """CREATE TABLE stock_names (
            symbol TEXT PRIMARY KEY,
            name   TEXT NOT NULL CHECK (name <> '')
        )""",
    ],
]
SCHEMA_VERSION = len(_MIGRATIONS)

SOURCE_LIVE, SOURCE_CLOSE_EST = "live", "close_est"  # 本金價值紀錄的來源
_TRADE_COLUMNS = "broker, trade_id, symbol, side, quantity, price, fee, tax, traded_at, fees_estimated"


class Storage:
    def __init__(self, db_path: str | Path) -> None:
        if str(db_path) != ":memory:":
            Path(db_path).parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()  # Streamlit 會從不同執行緒呼叫
        self._conn = sqlite3.connect(str(db_path), check_same_thread=False)
        self._migrate()

    def _migrate(self) -> None:
        with self._lock:
            self._conn.executescript(_BASE_SCHEMA)  # v0 的資料表；已存在就略過
            version = self._conn.execute("PRAGMA user_version").fetchone()[0]
            for target, step in enumerate(_MIGRATIONS[version:], start=version + 1):
                # 每一步單獨一個交易，失敗就整步回滾（sqlite3 不會自動替 ALTER 開交易，所以明確 BEGIN）
                self._conn.execute("BEGIN")
                try:
                    for sql in step:
                        self._conn.execute(sql)
                    self._conn.execute(f"PRAGMA user_version = {target}")
                except BaseException:
                    self._conn.rollback()
                    raise
                self._conn.commit()

    @property
    def schema_version(self) -> int:
        return self._conn.execute("PRAGMA user_version").fetchone()[0]

    def close(self) -> None:
        self._conn.close()

    # ---- 成交 ----
    def add_trades(self, trades: Iterable[Trade], recorded_at: datetime) -> list[Trade]:
        """寫入成交；同一券商同一成交序號只寫一次（冪等）。回傳真正新增的成交。"""
        with self._lock, self._conn:
            return [t for t in trades if self._insert_trade(t, recorded_at)]

    def _insert_trade(self, t: Trade, recorded_at: datetime) -> bool:
        cur = self._conn.execute(
            f"INSERT OR IGNORE INTO trades ({_TRADE_COLUMNS}, recorded_at) "  # noqa: S608 — 欄位為常數
            "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (
                t.broker,
                t.trade_id,
                t.symbol,
                t.side.value,
                t.quantity,
                str(t.price),
                str(t.fee),
                str(t.tax),
                t.traded_at.isoformat(),
                int(t.fees_estimated),
                recorded_at.isoformat(),
            ),
        )
        return cur.rowcount == 1

    def _insert_cash_flow(self, flow: CashFlow, replace: bool = False) -> bool:
        if flow.kind is CashFlowKind.PRESTART_GAIN:
            if flow.amount == 0:
                raise ValueError("記帳前累計損益為 0 時不需要記錄")
        elif flow.amount <= 0:
            raise ValueError("金額必須為正數，方向由類型決定")
        verb = "INSERT OR REPLACE" if replace else "INSERT OR IGNORE"
        cur = self._conn.execute(
            f"{verb} INTO cash_flows VALUES (?,?,?,?,?)",  # verb 只有兩種常數
            (flow.flow_id, flow.kind.value, str(flow.amount), flow.occurred_at.isoformat(), flow.note),
        )
        return cur.rowcount == 1

    # ---- 對帳單定稿 ----
    def finalized_through(self, broker: str) -> date | None:
        """這家券商已用對帳單定稿到哪一天（含）；從未定稿回傳 None。"""
        with self._lock:
            row = self._conn.execute("SELECT finalized_through FROM sync_state WHERE broker = ?", (broker,)).fetchone()
        return date.fromisoformat(row[0]) if row else None

    def replace_history(
        self, broker: str, start: date, end: date, trades: Iterable[Trade], recorded_at: datetime
    ) -> int:
        """用對帳單取代 start～end（含）這家券商的 API 成交，並記錄定稿日；同一個交易完成，失敗整筆回滾。

        手動輸入與期初持股不會被刪。回傳寫入的成交筆數。
        """
        rows = list(trades)
        bad = [t for t in rows if t.broker != broker or not start <= t.traded_at.date() <= end]
        if bad:
            raise ValueError(f"對帳單成交不在 {start}～{end} 或券商不符：{bad[0].trade_id}")
        with self._lock, self._conn:
            self._conn.execute(
                "DELETE FROM trades WHERE broker = ? AND traded_at >= ? AND traded_at < ? "
                "AND trade_id NOT LIKE ? AND trade_id NOT LIKE ?",
                (
                    broker,
                    start.isoformat(),
                    (end + timedelta(days=1)).isoformat(),
                    f"{MANUAL_ID_PREFIX}%",
                    f"{OPENING_ID_PREFIX}%",
                ),
            )
            written = sum(self._insert_trade(t, recorded_at) for t in rows)
            self._conn.execute("INSERT OR REPLACE INTO sync_state VALUES (?, ?)", (broker, end.isoformat()))
        return written

    # ---- 開始記帳前的手續費（月退用）----
    def prestart_fees(self, broker: str | None = None) -> dict[tuple[str, str], Decimal]:
        sql, args = "SELECT broker, month, fee_total FROM prestart_fees", ()
        if broker is not None:
            sql, args = sql + " WHERE broker = ?", (broker,)
        with self._lock:
            rows = self._conn.execute(sql, args).fetchall()
        return {(r[0], r[1]): Decimal(r[2]) for r in rows}

    def save_prestart_fees(self, broker: str, fees: dict[str, Decimal]) -> None:
        """整批取代這家券商的記錄（月份 → 手續費合計；0 也要存，代表已查過）。"""
        with self._lock, self._conn:
            self._conn.execute("DELETE FROM prestart_fees WHERE broker = ?", (broker,))
            self._conn.executemany(
                "INSERT INTO prestart_fees VALUES (?, ?, ?)", [(broker, m, str(v)) for m, v in sorted(fees.items())]
            )

    # ---- 期初持股 ----
    def add_opening(self, trade: Trade, recorded_at: datetime) -> bool:
        """期初持股：成交與等額「投入本金」同一個交易寫入，剩餘資金不變。已存在則不重複寫，回傳 False。"""
        if not trade.is_opening or trade.side is not Side.BUY:
            raise ValueError("期初持股必須是 opening- 開頭的買進")
        flow = CashFlow(
            opening_flow_id(trade.broker, trade.trade_id),
            CashFlowKind.DEPOSIT,
            -trade.cash_change,
            trade.traded_at,
            f"期初持股 {trade.symbol} {trade.quantity:,} 股（以券商成本轉入）",
        )
        with self._lock, self._conn:
            if not self._insert_trade(trade, recorded_at):
                return False
            if not self._insert_cash_flow(flow):
                raise ValueError(f"本金異動編號已存在：{flow.flow_id}")  # 讓整筆回滾
        return True

    def delete_opening(self, broker: str, trade_id: str) -> bool:
        """刪除期初持股，連同對應的投入本金一起刪。"""
        if not trade_id.startswith(OPENING_ID_PREFIX):
            raise ValueError("只能刪除期初持股")
        with self._lock, self._conn:
            cur = self._conn.execute("DELETE FROM trades WHERE broker = ? AND trade_id = ?", (broker, trade_id))
            self._conn.execute("DELETE FROM cash_flows WHERE flow_id = ?", (opening_flow_id(broker, trade_id),))
        return cur.rowcount == 1

    def list_trades(self, broker: str | None = None) -> list[Trade]:
        sql = f"SELECT {_TRADE_COLUMNS} FROM trades"  # noqa: S608 — 欄位為常數
        args: tuple[str, ...] = ()
        if broker is not None:
            sql += " WHERE broker = ?"
            args = (broker,)
        with self._lock:
            rows = self._conn.execute(sql + " ORDER BY traded_at, broker, trade_id", args).fetchall()
        return [
            Trade(
                broker=r[0],
                trade_id=r[1],
                symbol=r[2],
                side=Side(r[3]),
                quantity=r[4],
                price=Decimal(r[5]),
                fee=Decimal(r[6]),
                tax=Decimal(r[7]),
                traded_at=datetime.fromisoformat(r[8]),
                fees_estimated=bool(r[9]),
            )
            for r in rows
        ]

    def delete_manual_trade(self, broker: str, trade_id: str) -> bool:
        """只能刪手動輸入的成交；券商同步來的成交下次同步又會回來，刪了沒有意義。"""
        if not trade_id.startswith("manual-"):
            raise ValueError("只能刪除手動輸入的成交")
        with self._lock, self._conn:
            cur = self._conn.execute("DELETE FROM trades WHERE broker = ? AND trade_id = ?", (broker, trade_id))
        return cur.rowcount == 1

    # ---- 本金異動 ----
    def add_cash_flow(self, flow: CashFlow) -> bool:
        with self._lock, self._conn:
            return self._insert_cash_flow(flow)

    def list_cash_flows(self) -> list[CashFlow]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT flow_id, kind, amount, occurred_at, note FROM cash_flows ORDER BY occurred_at"
            ).fetchall()
        return [
            CashFlow(
                flow_id=r[0],
                kind=CashFlowKind(r[1]),
                amount=Decimal(r[2]),
                occurred_at=datetime.fromisoformat(r[3]),
                note=r[4],
            )
            for r in rows
        ]

    def upsert_cash_flow(self, flow: CashFlow) -> None:
        """新增或覆寫（給系統自動產生、會隨成交重算的紀錄使用，例如自動退佣）。"""
        with self._lock, self._conn:
            self._insert_cash_flow(flow, replace=True)

    def delete_cash_flow(self, flow_id: str) -> bool:
        with self._lock, self._conn:
            cur = self._conn.execute("DELETE FROM cash_flows WHERE flow_id = ?", (flow_id,))
        return cur.rowcount == 1

    # ---- 記帳前歷年明細 ----
    def list_history_events(self) -> list[HistoryEvent]:
        with self._lock:
            rows = self._conn.execute("SELECT day, kind, amount, note FROM history_events ORDER BY day, seq").fetchall()
        return [HistoryEvent(date.fromisoformat(r[0]), HistoryKind(r[1]), Decimal(r[2]), r[3]) for r in rows]

    def import_history(self, events: Iterable[HistoryEvent], prestart: CashFlow | None) -> None:
        """在同一個交易內：換掉全部歷年明細、寫入（或移除）記帳前累計損益。

        已存的走勢紀錄裡，記帳前累計損益之後的本金一起修正（先撤銷舊金額再套用新金額），
        今日損益與走勢才不會出現假的跳動。重複匯入同一份明細結果相同。
        """
        if prestart is not None and (
            prestart.flow_id != PRESTART_GAIN_ID or prestart.kind is not CashFlowKind.PRESTART_GAIN
        ):
            raise ValueError("記帳前累計損益的編號與類型不正確")
        with self._lock, self._conn:
            old = self._conn.execute(
                "SELECT amount, occurred_at FROM cash_flows WHERE flow_id = ?", (PRESTART_GAIN_ID,)
            ).fetchone()
            self._conn.execute("DELETE FROM history_events")
            self._conn.executemany(
                "INSERT INTO history_events (day, kind, amount, note) VALUES (?,?,?,?)",
                [(e.day.isoformat(), e.kind.value, str(e.amount), e.note) for e in events],
            )
            self._conn.execute("DELETE FROM cash_flows WHERE flow_id = ?", (PRESTART_GAIN_ID,))
            if old is not None:
                self._shift_net_deposit(datetime.fromisoformat(old[1]), Decimal(old[0]))
            if prestart is not None:
                self._insert_cash_flow(prestart)
                self._shift_net_deposit(prestart.occurred_at, -prestart.amount)

    def _shift_net_deposit(self, since: datetime, delta: Decimal) -> None:
        rows = self._conn.execute(
            "SELECT as_of, net_deposit FROM equity_history WHERE as_of >= ?", (since.isoformat(),)
        ).fetchall()
        self._conn.executemany(
            "UPDATE equity_history SET net_deposit = ? WHERE as_of = ?",
            [(str(Decimal(dep) + delta), as_of) for as_of, dep in rows],
        )

    # ---- 本金價值歷史 ----
    def save_snapshot(self, s: PortfolioSnapshot, source: str = SOURCE_LIVE) -> None:
        """記一筆本金價值；source 為 live（即時）或 close_est（用歷史收盤價補的估計值）。"""
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT OR REPLACE INTO equity_history (as_of, net_deposit, cash, market_value, total_equity, source)"
                " VALUES (?,?,?,?,?,?)",
                (
                    s.as_of.isoformat(),
                    str(s.net_deposit),
                    str(s.cash),
                    str(s.market_value),
                    str(s.total_equity),
                    source,
                ),
            )

    def snapshot_sources(self) -> dict[datetime, str]:
        """每筆本金價值紀錄的來源（live／close_est）。"""
        with self._lock:
            rows = self._conn.execute("SELECT as_of, source FROM equity_history").fetchall()
        return {datetime.fromisoformat(r[0]): r[1] for r in rows}

    # ---- 收盤補值進度 ----
    def closes_checked_through(self) -> date | None:
        """收盤補值已處理到哪一天（含）：之前的日子已補好或確認是休市日，不再查。"""
        with self._lock:
            row = self._conn.execute("SELECT value FROM app_state WHERE key = 'closes_checked_through'").fetchone()
        return date.fromisoformat(row[0]) if row else None

    def set_closes_checked_through(self, day: date) -> None:
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT OR REPLACE INTO app_state VALUES ('closes_checked_through', ?)", (day.isoformat(),)
            )

    # ---- 股名 ----
    def stock_names(self) -> dict[str, str]:
        """查到過的股名 {股票代號: 股名}；沒查到過的代號不在裡面。"""
        with self._lock:
            return dict(self._conn.execute("SELECT symbol, name FROM stock_names").fetchall())

    def save_stock_names(self, names: dict[str, str]) -> None:
        """新增或更新股名；空白的略過，不會蓋掉已存的股名。"""
        rows = [(symbol, name.strip()) for symbol, name in names.items() if name.strip()]
        with self._lock, self._conn:
            self._conn.executemany("INSERT OR REPLACE INTO stock_names VALUES (?, ?)", rows)

    def daily_equity(self, year: int | None = None) -> list[tuple[date, Decimal, Decimal, Decimal, Decimal]]:
        """每天一筆：取當天最後一次記錄。回傳（日期, 本金, 剩餘資金, 持股市值, 總價值），依日期排序。"""
        since = datetime(year, 1, 1) if year is not None else None
        last: dict[date, tuple[date, Decimal, Decimal, Decimal, Decimal]] = {}
        for t, deposit, cash, mv, equity in self.equity_history(since):
            if year is not None and t.year != year:
                continue
            last[t.date()] = (t.date(), deposit, cash, mv, equity)  # 依時間排序，後面的覆蓋前面
        return [last[d] for d in sorted(last)]

    def equity_years(self) -> list[int]:
        """有本金走勢紀錄的年份，新到舊。"""
        with self._lock:
            rows = self._conn.execute(
                "SELECT DISTINCT substr(as_of, 1, 4) FROM equity_history ORDER BY 1 DESC"
            ).fetchall()
        return [int(r[0]) for r in rows]

    def latest_snapshot_time(self) -> datetime | None:
        with self._lock:
            row = self._conn.execute("SELECT MAX(as_of) FROM equity_history").fetchone()
        return datetime.fromisoformat(row[0]) if row and row[0] else None

    def equity_history(
        self, since: datetime | None = None
    ) -> list[tuple[datetime, Decimal, Decimal, Decimal, Decimal]]:
        """回傳（時間, 投入本金, 剩餘資金, 持股市值, 本金價值）。"""
        sql = "SELECT as_of, net_deposit, cash, market_value, total_equity FROM equity_history"
        args: tuple[str, ...] = ()
        if since is not None:
            sql += " WHERE as_of >= ?"
            args = (since.isoformat(),)
        with self._lock:
            rows = self._conn.execute(sql + " ORDER BY as_of", args).fetchall()
        return [
            (datetime.fromisoformat(r[0]), Decimal(r[1]), Decimal(r[2]), Decimal(r[3]), Decimal(r[4])) for r in rows
        ]
