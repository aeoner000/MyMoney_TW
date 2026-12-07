"""儀表板實際執行測試（Streamlit AppTest）：模擬券商 + 模擬報價，確認畫面能跑完且數字出現。"""

from pathlib import Path

import pytest
from streamlit.testing.v1 import AppTest

APP = str(Path(__file__).resolve().parents[1] / "dashboard" / "app.py")


@pytest.fixture
def env(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)  # 不讀到專案內的 .env
    monkeypatch.setenv("MYMONEY_DB_PATH", str(tmp_path / "app.db"))
    monkeypatch.setenv("MYMONEY_BROKERS", "mock")
    monkeypatch.setenv("MYMONEY_QUOTES", "mock")
    import streamlit as st

    st.cache_resource.clear()
    yield
    st.cache_resource.clear()


def test_dashboard_renders_and_accepts_deposit(env):
    at = AppTest.from_file(APP, default_timeout=30).run()
    assert not at.exception
    labels = [m.label for m in at.metric]
    assert labels[:4] == ["總價值", "總價值（扣除尚未退回的折讓）", "剩餘資金", "持股市值"]

    def cash() -> int:
        return int(next(m for m in at.metric if m.label == "剩餘資金").value.replace(",", ""))

    before = cash()
    form_amount = next(n for n in at.number_input if n.label == "金額（元）")
    form_amount.set_value(3_000_000)
    next(b for b in at.button if b.label == "記錄").click()
    at.run()
    assert not at.exception
    assert cash() - before == 3_000_000


def test_every_sidebar_page_renders(env):
    at = AppTest.from_file(APP, default_timeout=30).run()
    nav = at.sidebar.radio[0]
    pages = ["持股", "本金走勢", "成交紀錄", "本金異動"]
    assert [o.split("　")[-1] for o in nav.options] == pages
    for name in pages:
        at.sidebar.radio[0].set_value(name)  # 每次執行後元件會重建，要重新取
        at.run()
        assert not at.exception, name
        assert any("### " in m.value and name in m.value for m in at.markdown), name  # 標題換成該頁
    # 本金走勢：有每日紀錄時顯示年度損益
    at.sidebar.radio[0].set_value("本金走勢")
    at.run()
    assert any(m.label == "年度損益（扣除本金進出）" for m in at.metric)
