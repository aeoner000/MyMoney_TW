"""儀表板實際執行測試（Streamlit AppTest）：模擬券商 + 模擬報價，確認一頁式畫面與各彈出視窗都能正常運作。"""

import re
from pathlib import Path

import pytest
from streamlit.testing.v1 import AppTest

from mymoney.service import Tracker

APP = str(Path(__file__).resolve().parents[1] / "dashboard" / "app.py")
REAL_START_SYNC = Tracker.start_sync


def _sync_now(self, force=False):
    """測試用：同步完才返回，畫面內容才固定；背景同步另有專門的測試。"""
    due = force or self.sync_due(self._clock())
    if due:
        self.refresh(force=True)
    return due


@pytest.fixture
def env(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)  # 不讀到專案內的 .env
    monkeypatch.setenv("MYMONEY_DB_PATH", str(tmp_path / "app.db"))
    monkeypatch.setenv("MYMONEY_BROKERS", "mock")
    monkeypatch.setenv("MYMONEY_QUOTES", "mock")
    monkeypatch.setattr(Tracker, "start_sync", _sync_now)
    import streamlit as st

    st.cache_resource.clear()
    yield
    st.cache_resource.clear()


def _html(at: AppTest) -> str:
    return "\n".join(m.value for m in at.markdown)


def _metric_value(at: AppTest, name: str) -> int:
    m = re.search(rf"data-metric='{re.escape(name)}'>([^<]+)<", _html(at))
    assert m is not None, f"找不到指標 {name}"
    return int(m.group(1).replace(",", ""))


def test_dashboard_renders_and_accepts_deposit(env):
    at = AppTest.from_file(APP, default_timeout=30).run()
    assert not at.exception
    html = _html(at)
    for label in (
        "總價值（含待退折讓）",
        "不含本月折讓",
        "今日損益",
        "總損益",
        "剩餘資金",
        "持股市值",
        "投入成本",
        "本金",
        "各年合計",
    ):
        assert label in html

    before = _metric_value(at, "cash")
    equity_before = _metric_value(at, "total_equity")
    at.button(key="open_cash_modal").click().run()
    assert not at.exception
    next(n for n in at.number_input if n.label == "金額（元）").set_value(3_000_000)
    next(b for b in at.button if b.label == "記錄").click()
    at.run()
    assert not at.exception
    assert _metric_value(at, "cash") - before == 3_000_000
    assert _metric_value(at, "total_equity") - equity_before == 3_000_000
    assert _metric_value(at, "net_deposit") >= 3_000_000
    assert _metric_value(at, "stock_cost") >= 0  # 持股的投入成本，和本金分開顯示


def test_chart_ranges_feed_tabs_and_dialogs(env):
    at = AppTest.from_file(APP, default_timeout=30).run()
    assert not at.exception

    for rng in ("3M", "今年", "全部", "自訂", "1M"):
        at.segmented_control(key="chart_range").set_value(rng).run()
        assert not at.exception

    # 自訂區間：出現日期選擇，選定後照常畫圖
    from datetime import date, timedelta

    at.segmented_control(key="chart_range").set_value("自訂").run()
    picker = next(d for d in at.date_input if d.key == "chart_custom")
    picker.set_value((date.today() - timedelta(days=7), date.today())).run()
    assert not at.exception
    assert "期間損益" in _html(at)

    # 手機底部分頁：每個分頁都能切換（實際只顯示哪張卡片由 CSS 控制，桌面看不到這列）
    for tab in ("走勢", "持股", "損益", "紀錄", "總覽"):
        at.segmented_control(key="m_tab").set_value(tab).run()
        assert not at.exception

    # 近期成交：全部成交彈窗與篩選元件
    at.button(key="open_feed_all").click().run()
    assert not at.exception
    assert any(s.key == "trade_broker_filter" for s in at.selectbox)
    assert any(t.key == "trade_symbol_filter" for t in at.text_input)

    # 本金與股利：切換分頁後開全部紀錄
    at = AppTest.from_file(APP, default_timeout=30).run()
    at.segmented_control(key="feed_tab").set_value("本金與股利").run()
    assert not at.exception
    at.button(key="open_feed_all").click().run()
    assert not at.exception

    # 帳戶與對帳彈窗：不輸出機密設定欄位
    at = AppTest.from_file(APP, default_timeout=30).run()
    at.button(key="open_accounts").click().run()
    assert not at.exception
    rendered = _html(at) + "\n".join(c.value for c in at.caption)
    assert "帳本與券商庫存核對" in rendered
    assert "password" not in rendered.lower()
    assert "cert_path" not in rendered.lower()


def test_lifetime_history_yearly_pnl_and_full_chart(env, tmp_path):
    from datetime import date, datetime
    from decimal import Decimal

    from mymoney.models import CashFlow, CashFlowKind, HistoryEvent, HistoryKind
    from mymoney.quotes.mock import MockQuotes
    from mymoney.storage import Storage

    at = AppTest.from_file(APP, default_timeout=30).run()  # 第一次開啟：建立模擬帳本與期初本金
    assert not at.exception
    st = Storage(tmp_path / "app.db")
    start = datetime.combine(date.today(), datetime.min.time())
    st.add_cash_flow(CashFlow("o1", CashFlowKind.DEPOSIT, Decimal("150000"), start, "期初餘額"))
    tracker = Tracker(st, [], MockQuotes())
    events = [
        HistoryEvent(date(2023, 9, 1), HistoryKind.DEPOSIT, Decimal("100000")),
        HistoryEvent(date(2024, 6, 3), HistoryKind.REALIZED, Decimal("12000")),
        HistoryEvent(date(2025, 4, 1), HistoryKind.REALIZED, Decimal("-3000")),
    ]
    tracker.apply_history_import(tracker.plan_history_import(events))
    st.close()

    at = AppTest.from_file(APP, default_timeout=30).run()
    assert not at.exception
    assert _metric_value(at, "net_deposit") == 100_000
    total = _metric_value(at, "total_return")
    years = [_metric_value(at, f"pnl_{y}") for y in (2023, 2024, 2025, 2026)]
    assert years[1:3] == [12_000, -3_000]
    assert sum(years) == total  # 各年度加總＝總損益
    at.segmented_control(key="chart_range").set_value("全部").run()
    assert not at.exception
    assert "記帳前以成本計" in _html(at)
    # 各月份：選 2024 年，各月加總＝該年度損益
    at.segmented_control(key="pnl_tab").set_value("各月份").run()
    assert not at.exception
    at.selectbox(key="pnl_year").set_value(2024).run()
    assert not at.exception
    months = [_metric_value(at, f"pnl_2024_{m:02d}") for m in range(1, 13)]
    assert sum(months) == 12_000 == _metric_value(at, "pnl_month_total")
    at.segmented_control(key="pnl_tab").set_value("報酬拆解").run()
    assert not at.exception
    assert "記帳前" in _html(at)


def test_schedule_dialog_reads_and_saves_with_fake_scheduler(env, monkeypatch):
    """排程設定視窗：用假的排程器，不碰這台電腦真正的工作排程。"""
    from datetime import datetime, time

    from mymoney import scheduler

    saved: list = []
    current = scheduler.ScheduleStatus(
        config=scheduler.make_config(True, [time(14)], range(5)),
        last_run=datetime(2026, 12, 9, 14),
        last_result=0,
        next_run=datetime(2026, 12, 10, 14),
        other_triggers=0,
    )

    def fake_apply(self, config):
        saved.append(config)
        return scheduler.ScheduleStatus(config, current.last_run, 0, current.next_run, 0)

    monkeypatch.setattr(scheduler.WindowsTaskScheduler, "status", lambda self: current)
    monkeypatch.setattr(scheduler.WindowsTaskScheduler, "apply", fake_apply)

    at = AppTest.from_file(APP, default_timeout=30).run()
    at.button(key="open_schedule").click().run()
    assert not at.exception
    assert "平日 14:00" in _html(at)
    next(t for t in at.text_input if t.label.startswith("時間")).set_value("09:30, 14:00")
    next(b for b in at.button if b.label == "儲存").click()
    at.run()
    assert not at.exception
    assert saved and saved[-1].times == (time(9, 30), time(14)) and saved[-1].weekdays == (0, 1, 2, 3, 4)
    assert any("已更新" in s.value for s in at.success)

    # 時間格式錯誤：顯示錯誤、不呼叫 apply
    count = len(saved)
    next(t for t in at.text_input if t.label.startswith("時間")).set_value("25:00")
    next(b for b in at.button if b.label == "儲存").click()
    at.run()
    assert len(saved) == count
    assert any("時間格式不對" in e.value for e in at.error)


def test_privacy_mode_hides_amounts(env):
    at = AppTest.from_file(APP, default_timeout=30).run()
    at.button(key="toggle_privacy").click().run()
    assert not at.exception
    assert "••••••" in _html(at)
    at.button(key="toggle_privacy").click().run()
    assert not at.exception
    assert "••••••" not in _html(at)


def test_page_is_drawn_while_sync_is_still_running(env, monkeypatch):
    """券商很慢時，各區塊要先用資料庫的資料畫出來，不能整頁空白；同步完成後換成最新資料。"""
    import threading

    from mymoney.brokers.mock import MockBroker

    monkeypatch.setattr(Tracker, "start_sync", REAL_START_SYNC)
    gate = threading.Event()
    original = MockBroker.fetch_new_trades

    def slow(self):
        assert gate.wait(30)
        return original(self)

    monkeypatch.setattr(MockBroker, "fetch_new_trades", slow)
    try:
        at = AppTest.from_file(APP, default_timeout=30).run()
        assert not at.exception
        html = _html(at)
        assert "data-metric='syncing'" in html and "同步完成後顯示" in html
        for label in ("總價值走勢", "持股", "各年合計", "帳戶與對帳"):
            assert label in html
        at.segmented_control(key="m_tab").set_value("持股").run()  # 同步中仍可切換分頁
        assert not at.exception and "data-metric='syncing'" in _html(at)
    finally:
        gate.set()
    for t in threading.enumerate():
        if t.name == "mymoney-sync":
            t.join(10)
    at.run()
    assert not at.exception
    assert "data-metric='syncing'" not in _html(at) and "同步完成後顯示" not in _html(at)


def test_feed_and_trades_dialog_show_name_of_sold_out_stock(env, tmp_path):
    from datetime import datetime, timedelta
    from decimal import Decimal

    from mymoney.models import CashFlow, CashFlowKind, Side, Trade
    from mymoney.storage import Storage

    now = datetime.now()
    st = Storage(tmp_path / "app.db")
    st.add_cash_flow(CashFlow("f1", CashFlowKind.DEPOSIT, Decimal("5000000"), now - timedelta(hours=1)))
    st.add_trades(
        [
            Trade("manual", "a", "3498", Side.BUY, 1000, Decimal("150"), Decimal(0), Decimal(0), now),
            Trade("manual", "b", "3498", Side.SELL, 1000, Decimal("151"), Decimal(0), Decimal(0), now),
        ],
        recorded_at=now,
    )
    st.save_stock_names({"3498": "陽程"})
    st.close()

    at = AppTest.from_file(APP, default_timeout=30).run()
    assert not at.exception
    assert _html(at).count("3498 陽程") == 2  # 買進、賣出兩筆都有股名
    at.button(key="open_feed_all").click().run()
    assert not at.exception
    table = next(d.value for d in at.dataframe if "股名" in d.value.columns)
    assert set(table.loc[table["股票"] == "3498", "股名"]) == {"陽程"}
