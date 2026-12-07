"""Streamlit 儀表板：即時顯示本金價值、剩餘資金、持股與成交紀錄。

啟動：uv run streamlit run dashboard/app.py
"""

from __future__ import annotations

import uuid
from datetime import datetime
from decimal import Decimal

import pandas as pd
import streamlit as st

from mymoney.brokers import create_broker
from mymoney.config import load_settings
from mymoney.models import CashFlow, CashFlowKind
from mymoney.service import refresh
from mymoney.storage import Storage

st.set_page_config(page_title="MyMoney_TW", layout="wide")
settings = load_settings()


@st.cache_resource
def get_storage() -> Storage:
    return Storage(settings.db_path)


@st.cache_resource
def get_broker():
    return create_broker(settings.broker)


def fmt(v: Decimal | None) -> str:
    return "—" if v is None else f"{v:,.0f}"


storage = get_storage()

with st.sidebar:
    st.header("本金異動")
    with st.form("cash_flow", clear_on_submit=True):
        kind = st.radio("類型", ["投入本金", "提出本金"], horizontal=True)
        amount = st.number_input("金額（元）", min_value=0, step=10000)
        note = st.text_input("備註")
        if st.form_submit_button("記錄") and amount > 0:
            storage.add_cash_flow(
                CashFlow(
                    flow_id=uuid.uuid4().hex,
                    kind=CashFlowKind.DEPOSIT if kind == "投入本金" else CashFlowKind.WITHDRAW,
                    amount=Decimal(int(amount)),
                    occurred_at=datetime.now(),
                    note=note,
                )
            )
            st.success("已記錄")
    interval = st.slider("自動更新間隔（秒）", 3, 60, 5)
    st.caption(f"券商來源：{settings.broker}（只讀，不下單）")


@st.fragment(run_every=interval)
def live_panel() -> None:
    try:
        new_count, s = refresh(get_broker(), storage)
    except NotImplementedError as e:
        st.error(f"券商介接尚未完成：{e}")
        return

    st.caption(f"更新時間 {s.as_of:%Y-%m-%d %H:%M:%S}　本次新增成交 {new_count} 筆")
    pct = s.total_return_pct
    c = st.columns(5)
    c[0].metric("投入本金", fmt(s.net_deposit))
    c[1].metric("剩餘資金", fmt(s.cash))
    c[2].metric("持股市值", fmt(s.market_value))
    c[3].metric("目前本金價值", fmt(s.total_equity),
                delta=None if pct is None else f"{pct:.2f}%")
    c[4].metric("已實現／未實現損益", f"{fmt(s.realized_pnl)} / {fmt(s.unrealized_pnl)}")

    if s.cash < 0:
        st.warning("剩餘資金為負：請先在左側記錄投入本金。")

    left, right = st.columns(2)
    with left:
        st.subheader("持股")
        st.dataframe(
            pd.DataFrame(
                [
                    {
                        "股票": p.symbol, "股數": p.quantity, "平均成本": float(p.avg_cost),
                        "現價": None if p.market_price is None else float(p.market_price),
                        "市值": None if p.market_value is None else float(p.market_value),
                        "未實現損益": None if p.unrealized_pnl is None else float(p.unrealized_pnl),
                    }
                    for p in s.positions
                ]
            ),
            hide_index=True,
            width="stretch",
        )
    with right:
        st.subheader("本金價值走勢")
        hist = storage.equity_history()
        if hist:
            df = pd.DataFrame(
                [(t, float(d), float(e)) for t, d, _, _, e in hist],
                columns=["時間", "投入本金", "本金價值"],
            ).set_index("時間")
            st.line_chart(df)

    st.subheader("成交紀錄")
    st.dataframe(
        pd.DataFrame(
            [
                {
                    "時間": t.traded_at, "券商": t.broker, "股票": t.symbol,
                    "買賣": "買" if t.side.value == "BUY" else "賣", "股數": t.quantity,
                    "價格": float(t.price), "手續費": float(t.fee), "交易稅": float(t.tax),
                    "現金變動": float(t.cash_change),
                }
                for t in reversed(storage.list_trades())
            ]
        ),
        hide_index=True,
        width="stretch",
    )


st.title("MyMoney_TW 本金即時追蹤")
live_panel()
