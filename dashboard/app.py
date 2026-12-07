"""Streamlit 儀表板：總價值、剩餘資金、持股、每日走勢、成交紀錄；主畫面「＋ 修改本金」輸入本金。

啟動：uv run streamlit run dashboard/app.py
計算規則都在 mymoney/，這裡只負責顯示與輸入。漲跌依台股習慣：紅漲綠跌。
"""

from __future__ import annotations

from datetime import datetime, time
from decimal import Decimal

import altair as alt
import pandas as pd
import streamlit as st

from mymoney.config import ConfigError, Settings, load_settings
from mymoney.manual import make_cash_flow
from mymoney.models import AUTO_REBATE_PREFIX, OPENING_ID_PREFIX, CashFlowKind, PortfolioSnapshot, Side, Trade
from mymoney.service import RefreshResult, Tracker
from mymoney.storage import Storage

st.set_page_config(page_title="我的錢 MyMoney_TW", page_icon="💰", layout="wide")

PAGES = {"持股": "📊", "本金走勢": "📈", "成交紀錄": "🧾", "本金異動": "💵"}
BROKER_LABELS = {"taishin": "台新", "kgi": "凱基", "mock": "模擬", "other": "其他"}
KIND_LABELS = {
    CashFlowKind.DEPOSIT: "投入本金",
    CashFlowKind.WITHDRAW: "提出本金",
    CashFlowKind.DIVIDEND: "現金股利",
    CashFlowKind.FEE_REBATE: "手續費退佣",
}
# 圖表配色：dataviz 參考色盤（已驗證色盲可分辨）第 1、2 格；文字一律用文字色，不用系列色
SERIES = {"總價值": "#257de0", "投入成本": "#f47230"}
UP, DOWN = "#d92d2d", "#13854e"  # 台股習慣：紅漲綠跌（只用在文字，搭配正負號，不單靠顏色）

st.markdown(
    """
    <style>
      [data-testid="stAppDeployButton"], #MainMenu, footer { display: none; }
      .block-container { padding-top: 2.2rem; max-width: 1280px; }
      [data-testid="stMetricValue"] { font-variant-numeric: tabular-nums; }
      [data-testid="stSidebar"] [role="radiogroup"] label { padding: 0.35rem 0; font-size: 1.05rem; }
      .mm-sub { color: #6b7280; font-size: 0.85rem; margin-top: -0.4rem; }
    </style>
    """,
    unsafe_allow_html=True,
)

try:
    settings: Settings = load_settings()
except ConfigError as e:
    st.error(f".env 設定有誤：{e}")
    st.stop()


@st.cache_resource
def get_storage(path: str) -> Storage:
    return Storage(path)


@st.cache_resource
def get_tracker(path: str) -> Tracker:
    return Tracker.from_settings(settings, get_storage(path))


storage = get_storage(str(settings.db_path))
tracker = get_tracker(str(settings.db_path))


def money(v: Decimal | float | None) -> str:
    return "—" if v is None else f"{v:,.0f}"


def signed(v: Decimal | float) -> str:
    return f"{v:+,.0f}"


def broker_label(name: str) -> str:
    return BROKER_LABELS.get(name, name)


def color_sign(v: object) -> str:
    """表格用：正數紅、負數綠。"""
    if isinstance(v, int | float) and v:
        return f"color: {UP if v > 0 else DOWN}"
    return ""


# ---------------- 側欄：只放四個功能 ----------------
with st.sidebar:
    st.markdown("## 💰 我的錢")
    page = st.radio("功能", list(PAGES), format_func=lambda p: f"{PAGES[p]}　{p}", label_visibility="collapsed")


# ---------------- 修改本金 ----------------
def cash_flow_form() -> None:
    with st.form("cash_flow", clear_on_submit=True, border=False):
        kind = st.radio("類型", list(KIND_LABELS), format_func=KIND_LABELS.get, horizontal=True)
        amount = st.number_input("金額（元）", min_value=0, step=10_000)
        day = st.date_input("日期", value=datetime.now().date())
        note = st.text_input("備註", placeholder="例：匯入台新交割戶")
        if st.form_submit_button("記錄", type="primary", width="stretch"):
            try:
                now = datetime.now()
                at = datetime.combine(day, time(8, 0))
                if day == now.date() and at > now:
                    at = now
                storage.add_cash_flow(make_cash_flow(kind, Decimal(int(amount)), at, note))
                st.success("已記錄")
            except ValueError as e:
                st.error(str(e))


# ---------------- 上方：提示與數字 ----------------
def show_alerts(r: RefreshResult) -> None:
    if r.ledger_error:
        st.error(f"帳本計算失敗：{r.ledger_error}", icon="⛔")
    for w in r.warnings:
        st.warning(w, icon="⚠️")
    for f in r.finalized:
        st.toast(
            f"{broker_label(f.broker)}：已用對帳單補齊 {f.start:%m/%d}～{f.end:%m/%d} 成交 {f.trades} 筆", icon="✅"
        )
    if r.opening_imported:
        st.toast(
            "已自動匯入期初持股："
            + "、".join(f"{broker_label(t.broker)} {t.symbol} {t.quantity:,} 股" for t in r.opening_imported),
            icon="✅",
        )
    if r.holdings_diffs:
        st.warning(
            "帳本持股和券商庫存不一致（可能有配股、匯撥或漏記）："
            + "；".join(
                f"{broker_label(d.broker)} {d.symbol} 帳本 {d.ledger_qty:,} 股／券商 {d.broker_qty:,} 股"
                for d in r.holdings_diffs
            ),
            icon="⚠️",
        )
    s = r.snapshot
    if s is not None:
        if not storage.list_cash_flows():
            st.info("還沒有輸入本金：請按右上「＋ 修改本金」輸入交割戶現在的現金。", icon="👉")
        elif s.cash < 0:
            st.warning("剩餘資金是負數：本金可能少記了，或有成交重複。", icon="⚠️")
        if s.missing_quotes:
            st.warning(f"取不到報價，暫以成本計算市值：{'、'.join(s.missing_quotes)}", icon="⚠️")


def show_metrics(s: PortfolioSnapshot) -> None:
    pct = s.total_return_pct
    this_year = storage.daily_equity(datetime.now().year)
    c = st.columns(4)
    c[0].metric(
        "總價值",
        money(s.total_equity),
        delta=None if pct is None else f"{signed(s.total_return)}（{pct:+.2f}%）",
        delta_color="inverse",  # 紅漲綠跌
        help=(
            "剩餘資金 + 持股市值 + 待退手續費折讓。漲跌是相對投入成本"
            f"（期初本金 + 期初持股成本 + 之後匯入 − 匯出）{money(s.net_deposit)}"
        ),
        border=True,
        chart_data=[float(d[4]) for d in this_year] if len(this_year) > 1 else None,
        chart_type="line",
    )
    c[1].metric(
        "總價值（扣除尚未退回的折讓）",
        money(s.total_equity - s.rebate_receivable),
        help="剩餘資金 + 持股市值；月退的手續費折讓退回後才算進來",
        border=True,
    )
    c[2].metric("剩餘資金", money(s.cash), help="交割戶現在能動用的錢", border=True)
    invested = s.market_value / s.total_equity * 100 if s.total_equity > 0 else Decimal(0)
    c[3].metric("持股市值", money(s.market_value), help=f"占總價值 {invested:.1f}%", border=True)

    parts = [
        ("未實現損益", s.unrealized_pnl),
        ("已實現損益", s.realized_pnl),
        ("現金股利", s.dividend_income),
        ("待退折讓", s.rebate_receivable),
    ]
    st.markdown(
        "　·　".join(
            f"{label} <b style='color:{UP if v > 0 else DOWN if v < 0 else 'inherit'}'>{signed(v) if v else '0'}</b>"
            for label, v in parts
        ),
        unsafe_allow_html=True,
    )


# ---------------- 各功能頁 ----------------
def page_positions(s: PortfolioSnapshot) -> None:
    if not s.positions:
        st.info("目前沒有持股。")
        return
    df = pd.DataFrame(
        [
            {
                "股票": p.symbol,
                "名稱": p.name,
                "股數": p.quantity,
                "平均成本": float(p.avg_cost),
                "現價": None if p.market_price is None else float(p.market_price),
                "市值": float(p.market_value if p.market_value is not None else p.cost_basis),
                "未實現損益": None if p.unrealized_pnl is None else float(p.unrealized_pnl),
                "報酬率": None
                if p.unrealized_pnl is None or p.cost_basis == 0
                else float(p.unrealized_pnl / p.cost_basis * 100),
                "占總價值": float((p.market_value or p.cost_basis) / s.total_equity * 100) if s.total_equity > 0 else 0,
            }
            for p in s.positions
        ]
    ).sort_values("市值", ascending=False)
    styled = df.style.map(color_sign, subset=["未實現損益", "報酬率"])
    st.dataframe(
        styled,
        hide_index=True,
        width="stretch",
        column_config={
            "股數": st.column_config.NumberColumn(format="localized"),
            "平均成本": st.column_config.NumberColumn(format="%.2f"),
            "現價": st.column_config.NumberColumn(format="%.2f"),
            "市值": st.column_config.NumberColumn(format="localized"),
            "未實現損益": st.column_config.NumberColumn(format="%+,.0f"),
            "報酬率": st.column_config.NumberColumn(format="%+.2f%%"),
            "占總價值": st.column_config.ProgressColumn(format="%.1f%%", min_value=0, max_value=100),
        },
    )


def equity_chart(df: pd.DataFrame) -> alt.LayerChart:
    """每日總價值與投入成本：2px 線、細淡格線、滑鼠十字線＋提示框（dataviz 規範）。"""
    long = df.melt(id_vars="日期", value_vars=list(SERIES), var_name="項目", value_name="金額")
    color = alt.Color(
        "項目:N",
        scale=alt.Scale(domain=list(SERIES), range=list(SERIES.values())),
        legend=alt.Legend(orient="top", title=None, symbolType="stroke", labelFontSize=13),
    )
    x = alt.X("日期:T", axis=alt.Axis(format="%m/%d", title=None, grid=False, labelColor="#6b7280", tickCount=8))
    y = alt.Y(
        "金額:Q",
        scale=alt.Scale(zero=False, nice=True),
        axis=alt.Axis(format=",.0f", title=None, gridColor="#ececec", domain=False, ticks=False, labelColor="#6b7280"),
    )
    base = alt.Chart(long).encode(x=x, y=y, color=color)
    hover = alt.selection_point(nearest=True, on="pointerover", fields=["日期"], empty=False, clear="pointerout")
    line = base.mark_line(strokeWidth=2, strokeCap="round", strokeJoin="round")
    always = len(df) < 2  # 只有一天時線畫不出來，直接顯示點
    dots = base.mark_point(size=70, filled=True, stroke="white", strokeWidth=2, opacity=1).encode(
        opacity=alt.value(1) if always else alt.condition(hover, alt.value(1), alt.value(0))
    )
    rule = (
        alt.Chart(df)
        .mark_rule(color="#9ca3af", strokeWidth=1)
        .encode(
            x="日期:T",
            opacity=alt.condition(hover, alt.value(1), alt.value(0)),
            tooltip=[
                alt.Tooltip("日期:T", format="%Y/%m/%d"),
                alt.Tooltip("總價值:Q", format=",.0f"),
                alt.Tooltip("投入成本:Q", format=",.0f"),
                alt.Tooltip("剩餘資金:Q", format=",.0f"),
                alt.Tooltip("持股市值:Q", format=",.0f"),
            ],
        )
        .add_params(hover)
    )
    return (line + dots + rule).properties(height=380).configure_view(strokeWidth=0)


def page_history() -> None:
    years = storage.equity_years()
    if not years:
        st.info("還沒有走勢紀錄；每次同步後會記一筆，每天取最後一筆畫圖。")
        return
    year = st.segmented_control(
        "年度", years, default=years[0], required=True, format_func=lambda y: f"{y} 年", label_visibility="collapsed"
    )
    rows = storage.daily_equity(year)
    df = pd.DataFrame(
        [(d, float(a), float(c), float(m), float(e)) for d, a, c, m, e in rows],
        columns=["日期", "投入成本", "剩餘資金", "持股市值", "總價值"],
    )
    df["日期"] = pd.to_datetime(df["日期"])
    first, last = df.iloc[0], df.iloc[-1]
    # 年度損益扣掉年內本金進出：(年末總價值 − 年初總價值) − (年末投入成本 − 年初投入成本)
    gain = (last["總價值"] - first["總價值"]) - (last["投入成本"] - first["投入成本"])
    c = st.columns(3)
    c[0].metric(f"{first['日期']:%m/%d} 總價值", money(first["總價值"]), border=True)
    c[1].metric(f"{last['日期']:%m/%d} 總價值", money(last["總價值"]), border=True)
    c[2].metric(
        "年度損益（扣除本金進出）",
        signed(gain),
        delta=f"{gain / first['總價值'] * 100:+.2f}%" if first["總價值"] else None,
        delta_color="inverse",
        border=True,
    )
    st.altair_chart(equity_chart(df), width="stretch")
    with st.expander(f"每日數字（{len(df)} 天）"):
        st.dataframe(
            df.sort_values("日期", ascending=False),
            hide_index=True,
            width="stretch",
            column_config={
                "日期": st.column_config.DateColumn(format="YYYY/MM/DD"),
                **{
                    k: st.column_config.NumberColumn(format="localized")
                    for k in ("投入成本", "剩餘資金", "持股市值", "總價值")
                },
            },
        )


def trade_source(t: Trade) -> str:
    if t.is_opening:
        return "期初持股"
    if t.is_manual:
        return "手動"
    return "估算" if t.fees_estimated else "對帳單"


def trade_label(t: Trade) -> str:
    return (
        f"{t.traded_at:%Y-%m-%d} {broker_label(t.broker)} {t.symbol} "
        f"{'買' if t.side is Side.BUY else '賣'} {t.quantity:,} 股 @ {t.price:,.2f}"
    )


def page_trades() -> None:
    trades = list(reversed(storage.list_trades()))
    if not trades:
        st.info("還沒有成交紀錄。")
        return
    df = pd.DataFrame(
        [
            {
                "時間": t.traded_at,
                "券商": broker_label(t.broker),
                "股票": t.symbol,
                "買賣": "買進" if t.side is Side.BUY else "賣出",
                "股數": t.quantity,
                "價格": float(t.price),
                "手續費": float(t.fee),
                "交易稅": float(t.tax),
                "現金變動": float(t.cash_change),
                "資料來源": trade_source(t),
            }
            for t in trades
        ]
    )
    styled = df.style.map(lambda v: f"color: {UP if v == '買進' else DOWN}", subset=["買賣"]).map(
        color_sign, subset=["現金變動"]
    )
    st.dataframe(
        styled,
        hide_index=True,
        width="stretch",
        column_config={
            "時間": st.column_config.DatetimeColumn(format="YYYY/MM/DD HH:mm"),
            "股數": st.column_config.NumberColumn(format="localized"),
            "價格": st.column_config.NumberColumn(format="%.2f"),
            "手續費": st.column_config.NumberColumn(format="localized"),
            "交易稅": st.column_config.NumberColumn(format="localized"),
            "現金變動": st.column_config.NumberColumn(format="%+,.0f"),
            "資料來源": st.column_config.TextColumn(help="估算：今日即時成交，費用依費率估；對帳單：券商實際費用"),
        },
    )
    deletable = [t for t in trades if t.is_manual or t.is_opening]
    if deletable:
        with st.expander("刪除手動或期初持股紀錄"):
            pick = st.selectbox("選擇", deletable, format_func=trade_label, key="del_trade")
            st.caption("期初持股會連同投入成本一起刪；某券商期初持股全刪後，下次同步會自動重新匯入。")
            if st.button("刪除", key="del_trade_btn"):
                if pick.is_opening:
                    storage.delete_opening(pick.broker, pick.trade_id)
                else:
                    storage.delete_manual_trade(pick.broker, pick.trade_id)
                st.rerun()


def page_cash_flows() -> None:
    flows = list(reversed(storage.list_cash_flows()))
    if not flows:
        st.info("還沒有本金異動，按右上「＋ 修改本金」新增。")
        return
    df = pd.DataFrame(
        [
            {
                "日期": f.occurred_at.date(),
                "類型": "期初持股成本" if f.flow_id.startswith(OPENING_ID_PREFIX) else KIND_LABELS[f.kind],
                "金額": float(f.cash_change),
                "備註": f.note,
            }
            for f in flows
        ]
    )
    st.dataframe(
        df.style.map(color_sign, subset=["金額"]),
        hide_index=True,
        width="stretch",
        column_config={
            "日期": st.column_config.DateColumn(format="YYYY/MM/DD"),
            "金額": st.column_config.NumberColumn(format="%+,.0f"),
        },
    )
    deletable = [f for f in flows if not f.flow_id.startswith((AUTO_REBATE_PREFIX, OPENING_ID_PREFIX))]
    if deletable:
        with st.expander("刪除本金異動"):
            pick = st.selectbox(
                "選擇",
                deletable,
                key="del_flow",
                format_func=lambda f: f"{f.occurred_at:%Y-%m-%d} {KIND_LABELS[f.kind]} {money(f.amount)} {f.note}",
            )
            st.caption("自動折讓依成交重算、期初持股成本跟著持股，這兩種不能在這裡刪。")
            if st.button("刪除", key="del_flow_btn"):
                storage.delete_cash_flow(pick.flow_id)
                st.rerun()


def show_rebates(r: RefreshResult) -> None:
    if not r.pending_rebates:
        return
    with st.expander(f"待退手續費折讓明細（共 {money(sum(p.amount for p in r.pending_rebates))}）"):
        st.dataframe(
            pd.DataFrame(
                [
                    {
                        "券商": broker_label(p.broker),
                        "月份": p.month,
                        "手續費": float(p.fee_total),
                        "退回比例": float(p.rate),
                        "折讓": float(p.amount),
                        "退回日": p.pay_at.date(),
                    }
                    for p in r.pending_rebates
                ]
            ),
            hide_index=True,
            width="stretch",
            column_config={
                "手續費": st.column_config.NumberColumn(format="localized"),
                "折讓": st.column_config.NumberColumn(format="localized"),
                "退回日": st.column_config.DateColumn(format="YYYY/MM/DD"),
            },
        )


# ---------------- 主畫面 ----------------
@st.fragment(run_every=settings.sync_seconds)
def live_panel() -> None:
    head, b1, b2 = st.columns([6, 2, 2], vertical_alignment="center")
    force = b1.button("↻ 立即更新", width="stretch", help="向券商查成交、庫存，並更新報價")
    with b2.popover("＋ 修改本金", width="stretch"):
        cash_flow_form()
    r = tracker.refresh(force=force)
    head.markdown(f"### {PAGES[page]} {page}")
    synced = f"{r.last_sync_at:%m/%d %H:%M}" if r.last_sync_at else "尚未查詢"
    head.markdown(
        f"<div class='mm-sub'>上次向券商查詢 {synced}　·　每 {settings.sync_seconds // 60} 分鐘自動更新</div>",
        unsafe_allow_html=True,
    )
    show_alerts(r)
    if r.snapshot is not None:
        show_metrics(r.snapshot)
        show_rebates(r)
    st.divider()
    if page == "持股":
        if r.snapshot is not None:
            page_positions(r.snapshot)
    elif page == "本金走勢":
        page_history()
    elif page == "成交紀錄":
        page_trades()
    else:
        page_cash_flows()


live_panel()
