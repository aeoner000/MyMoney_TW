"""SQLite 儲存測試：冪等寫入、Decimal 不失真、刪除限制、舊資料庫升級。"""

import sqlite3
from datetime import date, datetime
from decimal import Decimal

import pytest

from mymoney.models import CashFlow, CashFlowKind, HistoryEvent, HistoryKind, PortfolioSnapshot, Side, Trade
from mymoney.storage import _BASE_SCHEMA, _MIGRATIONS, SCHEMA_VERSION, Storage

NOW = datetime(2026, 12, 7, 13, 30)


def _trade(tid="A1", broker="taishin"):
    return Trade(broker, tid, "2330", Side.BUY, 1, Decimal("1000.05"), Decimal("20"), Decimal("0"), NOW, True)


def test_trades_idempotent_and_exact():
    st = Storage(":memory:")
    t = _trade()
    assert st.add_trades([t, t], NOW) == [t]
    assert st.add_trades([t], NOW) == []
    assert st.list_trades() == [t]
    assert st.list_trades(broker="kgi") == []


def test_only_manual_trades_can_be_deleted():
    st = Storage(":memory:")
    st.add_trades([_trade("A1"), _trade("manual-x")], NOW)
    with pytest.raises(ValueError):
        st.delete_manual_trade("taishin", "A1")
    assert st.delete_manual_trade("taishin", "manual-x")
    assert [t.trade_id for t in st.list_trades()] == ["A1"]


def test_cash_flows_add_delete_and_reject_non_positive():
    st = Storage(":memory:")
    f = CashFlow("f1", CashFlowKind.DIVIDEND, Decimal("123.5"), NOW, "股利")
    assert st.add_cash_flow(f)
    assert st.list_cash_flows() == [f]
    with pytest.raises(ValueError):
        st.add_cash_flow(CashFlow("f2", CashFlowKind.DEPOSIT, Decimal("0"), NOW))
    assert st.delete_cash_flow("f1")
    assert st.list_cash_flows() == []


def test_upgrade_from_version_0(tmp_path):
    """第一版資料庫：trades 沒有 fees_estimated，cash_flows 只允許入金／出金。"""
    db = tmp_path / "old.db"
    conn = sqlite3.connect(db)
    conn.executescript("""
        CREATE TABLE trades (broker TEXT NOT NULL, trade_id TEXT NOT NULL, symbol TEXT NOT NULL,
            side TEXT NOT NULL CHECK (side IN ('BUY','SELL')), quantity INTEGER NOT NULL CHECK (quantity > 0),
            price TEXT NOT NULL, fee TEXT NOT NULL, tax TEXT NOT NULL, traded_at TEXT NOT NULL,
            recorded_at TEXT NOT NULL, PRIMARY KEY (broker, trade_id));
        CREATE TABLE cash_flows (flow_id TEXT PRIMARY KEY,
            kind TEXT NOT NULL CHECK (kind IN ('DEPOSIT','WITHDRAW')), amount TEXT NOT NULL,
            occurred_at TEXT NOT NULL, note TEXT NOT NULL DEFAULT '');
        INSERT INTO trades VALUES ('kgi','T1','2330','BUY',1000,'500','20','0','2026-12-01T09:00:00','x');
        INSERT INTO cash_flows VALUES ('f1','DEPOSIT','1000','2026-12-01T08:00:00','');
    """)
    conn.commit()
    conn.close()

    st = Storage(db)
    assert st.schema_version == SCHEMA_VERSION
    assert st.list_trades()[0].fees_estimated is False
    assert st.list_cash_flows()[0].amount == Decimal("1000")
    assert st.add_cash_flow(CashFlow("f2", CashFlowKind.DIVIDEND, Decimal("5"), NOW))
    st.close()
    assert Storage(db).schema_version == SCHEMA_VERSION  # 再開一次不會重跑升級


def test_equity_history_since(tmp_path):
    from mymoney.models import PortfolioSnapshot

    st = Storage(tmp_path / "h.db")
    for minute in (0, 10):
        st.save_snapshot(PortfolioSnapshot(NOW.replace(minute=minute), Decimal(1), Decimal(1), (), Decimal(0)))
    assert len(st.equity_history()) == 2
    assert len(st.equity_history(since=NOW.replace(minute=5))) == 1
    assert st.latest_snapshot_time() == NOW.replace(minute=10)


def test_fee_rebate_kind_after_upgrade(tmp_path):
    st = Storage(tmp_path / "r.db")
    assert st.add_cash_flow(CashFlow("r1", CashFlowKind.FEE_REBATE, Decimal("1026"), NOW, "11 月退佣"))
    assert st.list_cash_flows()[0].kind is CashFlowKind.FEE_REBATE


def test_daily_equity_keeps_last_record_per_day_and_filters_year():
    from mymoney.models import PortfolioSnapshot

    st = Storage(":memory:")
    for when, equity in (
        (datetime(2025, 12, 31, 13, 30), 90),
        (datetime(2026, 1, 2, 9, 0), 100),
        (datetime(2026, 1, 2, 13, 30), 110),  # 同一天取最後一筆
        (datetime(2026, 1, 5, 10, 0), 120),
    ):
        st.save_snapshot(PortfolioSnapshot(when, Decimal(80), Decimal(equity), (), Decimal(0)))
    assert st.equity_years() == [2026, 2025]
    days = st.daily_equity(2026)
    assert [(d[0].day, d[4]) for d in days] == [(2, Decimal(110)), (5, Decimal(120))]
    assert len(st.daily_equity()) == 3


def test_upgrade_from_version_4_adds_prestart_gain_and_history(tmp_path):
    """v4 資料庫（cash_flows 不允許 PRESTART_GAIN、沒有 history_events）升級後保留舊資料。"""
    db = tmp_path / "v4.db"
    conn = sqlite3.connect(db)
    conn.executescript(_BASE_SCHEMA)
    for step in _MIGRATIONS[:4]:
        for sql in step:
            conn.execute(sql)
    conn.execute("PRAGMA user_version = 4")
    conn.execute("INSERT INTO cash_flows VALUES ('f1','DEPOSIT','1000','2026-12-07T08:00:00','期初')")
    conn.commit()
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("INSERT INTO cash_flows VALUES ('p','PRESTART_GAIN','1','2026-12-07T08:00:00','')")
    conn.close()

    st = Storage(db)
    assert st.schema_version == SCHEMA_VERSION
    assert st.list_cash_flows()[0].note == "期初"
    assert st.add_cash_flow(CashFlow("prestart-gain", CashFlowKind.PRESTART_GAIN, Decimal("-5"), NOW))
    assert st.list_history_events() == []


def test_import_history_replaces_events_and_shifts_saved_deposit_idempotently():
    st = Storage(":memory:")
    start = datetime(2026, 12, 7, 8, 0)
    st.add_cash_flow(CashFlow("o1", CashFlowKind.DEPOSIT, Decimal("1000"), start))
    before = PortfolioSnapshot(datetime(2026, 12, 6, 13, 30), Decimal("1000"), Decimal(0), (), Decimal(0))
    after = PortfolioSnapshot(datetime(2026, 12, 7, 13, 30), Decimal("1000"), Decimal("1000"), (), Decimal(0))
    st.save_snapshot(before)
    st.save_snapshot(after)
    events = [HistoryEvent(date(2025, 1, 2), HistoryKind.DEPOSIT, Decimal("700"), "x")]

    def prestart(amount):
        return CashFlow("prestart-gain", CashFlowKind.PRESTART_GAIN, Decimal(amount), start)

    for _ in range(2):  # 重複匯入結果相同
        st.import_history(events, prestart("300"))
    assert st.list_history_events() == events
    deposits = [row[1] for row in st.equity_history()]
    assert deposits == [Decimal("1000"), Decimal("700")]  # 只修正記帳前損益之後的紀錄
    assert sum(f.deposit_change for f in st.list_cash_flows()) == Decimal("700")

    st.import_history(events[:0], prestart("250"))  # 改金額：先撤銷舊的再套用新的
    assert [row[1] for row in st.equity_history()] == [Decimal("1000"), Decimal("750")]
    assert st.list_history_events() == []
    st.import_history(events, None)  # 不再需要調整時移除
    assert [row[1] for row in st.equity_history()] == [Decimal("1000"), Decimal("1000")]
    assert [f.flow_id for f in st.list_cash_flows()] == ["o1"]

    with pytest.raises(ValueError):
        st.import_history(events, CashFlow("other", CashFlowKind.PRESTART_GAIN, Decimal("1"), start))


def test_upgrade_from_version_5_marks_old_snapshots_live(tmp_path):
    """v5 資料庫（equity_history 沒有 source、沒有 app_state）升級後，舊紀錄標為 live。"""
    db = tmp_path / "v5.db"
    conn = sqlite3.connect(db)
    conn.executescript(_BASE_SCHEMA)
    for step in _MIGRATIONS[:5]:
        for sql in step:
            conn.execute(sql)
    conn.execute("PRAGMA user_version = 5")
    conn.execute("INSERT INTO equity_history VALUES ('2026-12-07T20:00:00','1000','1000','0','1000')")
    conn.commit()
    conn.close()

    st = Storage(db)
    assert st.schema_version == SCHEMA_VERSION
    assert st.snapshot_sources() == {datetime(2026, 12, 7, 20, 0): "live"}
    assert st.closes_checked_through() is None


def test_snapshot_source_and_close_progress():
    st = Storage(":memory:")
    snap = PortfolioSnapshot(NOW, Decimal("1000"), Decimal("1000"), (), Decimal(0))
    st.save_snapshot(snap, source="close_est")
    assert st.snapshot_sources() == {NOW: "close_est"}
    assert st.equity_history()[0][4] == Decimal("1000")
    with pytest.raises(sqlite3.IntegrityError):
        st.save_snapshot(snap, source="guess")
    st.set_closes_checked_through(date(2026, 12, 5))
    st.set_closes_checked_through(date(2026, 12, 7))
    assert st.closes_checked_through() == date(2026, 12, 7)


def test_upgrade_from_version_6_adds_stock_names_and_keeps_trades(tmp_path):
    db = tmp_path / "v6.db"
    conn = sqlite3.connect(db)
    conn.executescript(_BASE_SCHEMA)
    for step in _MIGRATIONS[:6]:
        for sql in step:
            conn.execute(sql)
    conn.execute("PRAGMA user_version = 6")
    conn.execute(
        "INSERT INTO trades (broker, trade_id, symbol, side, quantity, price, fee, tax, traded_at, recorded_at)"
        " VALUES ('mock', 'T1', '3498', 'BUY', 1000, '150', '20', '0', '2026-12-07T09:00:00', '2026-12-07T09:01:00')"
    )
    conn.commit()
    conn.close()

    st = Storage(db)
    assert st.schema_version == SCHEMA_VERSION
    assert [t.symbol for t in st.list_trades()] == ["3498"]
    assert st.stock_names() == {}


def test_stock_names_update_but_blank_never_overwrites():
    st = Storage(":memory:")
    st.save_stock_names({"3498": "陽程", "6526": " ", "2480": "舊名"})
    st.save_stock_names({"3498": "", "2480": "敦陽科"})
    assert st.stock_names() == {"3498": "陽程", "2480": "敦陽科"}
