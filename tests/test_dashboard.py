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
    assert "目前本金價值" in labels and "剩餘資金" in labels

    form_amount = next(n for n in at.number_input if n.label == "金額（元）")
    form_amount.set_value(3_000_000)
    next(b for b in at.button if b.label == "記錄").click()
    at.run()
    assert not at.exception
    deposit = next(m for m in at.metric if m.label == "投入本金")
    assert deposit.value == "3,000,000"
