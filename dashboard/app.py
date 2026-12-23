"""Streamlit 儀表板：深色交易終端風格的一頁式畫面（桌面一個畫面看完，整頁不捲動）。

啟動：uv run streamlit run dashboard/app.py
計算規則都在 mymoney/，這裡只負責顯示與輸入。漲跌依台股習慣：紅漲綠跌。
不常用的功能（全部成交、本金異動、帳戶對帳、記本金、排程設定）放在彈出視窗。
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime, time, timedelta
from decimal import Decimal
from html import escape

import altair as alt
import pandas as pd
import streamlit as st

from mymoney.config import ConfigError, Settings, load_settings
from mymoney.ledger import (
    LedgerError,
    MonthGain,
    Sale,
    YearGain,
    change_since_previous_day,
    realized_by_trade,
    rebate_for_month,
    weighted_gain,
)
from mymoney.manual import make_cash_flow
from mymoney.models import (
    AUTO_REBATE_PREFIX,
    OPENING_ID_PREFIX,
    PRESTART_GAIN_ID,
    CashFlow,
    CashFlowKind,
    PortfolioSnapshot,
    Side,
    Trade,
)
from mymoney.scheduler import (
    WEEKDAY_LABELS,
    SchedulerError,
    WindowsTaskScheduler,
    describe,
    make_config,
    parse_times,
    result_text,
)
from mymoney.service import RefreshResult, Tracker
from mymoney.storage import Storage

st.set_page_config(page_title="我的錢 MyMoney_TW", page_icon="💰", layout="wide", initial_sidebar_state="collapsed")

BROKER_LABELS = {"taishin": "台新", "kgi": "凱基", "mock": "模擬", "other": "其他"}
QUOTE_LABELS = {"taishin": "台新即時（證交所備援）", "twse": "證交所即時", "mock": "模擬報價"}
KIND_LABELS = {
    CashFlowKind.DEPOSIT: "投入本金",
    CashFlowKind.WITHDRAW: "提出本金",
    CashFlowKind.DIVIDEND: "現金股利",
    CashFlowKind.FEE_REBATE: "手續費退佣",
    CashFlowKind.PRESTART_GAIN: "記帳前累計損益",
}
KIND_TAGS = {
    CashFlowKind.DEPOSIT: "投入",
    CashFlowKind.WITHDRAW: "提出",
    CashFlowKind.DIVIDEND: "股利",
    CashFlowKind.FEE_REBATE: "退佣",
    CashFlowKind.PRESTART_GAIN: "結轉",
}
CUSTOM_RANGE = "自訂"
CHART_RANGES = ("1M", "3M", "今年", "全部", CUSTOM_RANGE)
FEED_TABS = ("近期成交", "本金與股利")
PNL_TABS = ("各年度", "各月份", "報酬拆解")
# 手機一頁式：底部分頁一次只顯示一張卡片；總覽另外展開主數字的剩餘資金、本金、持股市值
MOBILE_TABS = ("總覽", "走勢", "持股", "損益", "紀錄")
MOBILE_CARDS = {
    "總覽": "card_accounts",
    "走勢": "card_chart",
    "持股": "card_holdings",
    "損益": "card_pnl",
    "紀錄": "card_feed",
}
FEED_LIMIT = 12
SYNC_POLL_SECONDS = 2  # 背景同步時，每隔幾秒看一次完成了沒

# 色票：深色交易終端；紅漲綠跌只用在損益與買賣
MUTED = "#8b97a6"
TEXT = "#e6edf3"
ACCENT = "#f5b544"
LINE = "#4ea1ff"
UP, DOWN = "#ff6b6b", "#2fbf71"
SERIES = {"總價值": LINE, "本金": ACCENT}

st.markdown(
    """
    <style>
      [data-testid="stHeader"], [data-testid="stToolbar"], [data-testid="stDecoration"],
      [data-testid="stAppDeployButton"], [data-testid="stSidebar"], [data-testid="collapsedControl"],
      [data-testid="stSidebarCollapsedControl"], #MainMenu, footer { display: none !important; }
      .block-container { max-width: 1680px; padding: 0.55rem 0.9rem 0.2rem !important; }
      [data-testid="stVerticalBlock"] { gap: 0.6rem; }
      .mm-n { font-family: "Cascadia Mono", Consolas, "JetBrains Mono", monospace; font-variant-numeric: tabular-nums; }
      .mm-muted { color: #8b97a6; }
      .mm-up { color: #ff6b6b !important; } .mm-down { color: #2fbf71 !important; }

      /* 頂列 */
      .mm-top { display: flex; align-items: center; gap: 0.9rem; min-width: 0; white-space: nowrap; overflow: hidden; }
      .mm-logo { width: 30px; height: 30px; border-radius: 7px; background: #f5b544; flex: none;
                 display: flex; align-items: center; justify-content: center; }
      .mm-brand { font-weight: 700; font-size: 1.05rem; }
      .mm-chip { font-size: 0.72rem; padding: 1px 8px; border: 1px solid #2a3542; border-radius: 99px; color: #8b97a6; }
      .mm-status { font-size: 0.76rem; color: #8b97a6; display: flex; gap: 0.8rem; overflow: hidden; }
      .stButton button, [data-testid="stPopover"] button {
        min-height: 34px; padding: 0.2rem 0.7rem; font-size: 0.82rem;
      }
      .stButton button[kind="primary"] { color: #0b0f14 !important; font-weight: 600; }

      /* 主數字列 */
      .mm-kpi { display: grid; grid-template-columns: 1.75fr repeat(5, minmax(0, 1fr));
                background: #11161d; border: 1px solid #1f2833; border-radius: 12px;
                margin-bottom: 1rem; /* 抵掉 Streamlit 文字區塊的 -1rem 下邊距，避免壓到下方卡片 */ }
      .mm-kpi > div { padding: 0.6rem 1rem; min-width: 0; }
      .mm-kpi > div + div { border-left: 1px solid #1f2833; }
      .mm-lbl { font-size: 0.76rem; color: #8b97a6; white-space: nowrap; }
      .mm-big { font-size: 2rem; font-weight: 600; letter-spacing: -0.02em; line-height: 1.2; }
      .mm-mid { font-size: 1.35rem; font-weight: 600; margin-top: 0.3rem; line-height: 1.25; }
      .mm-sub { font-size: 0.76rem; color: #8b97a6; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }

      /* 面板 */
      .st-key-card_chart, .st-key-card_holdings, .st-key-card_feed, .st-key-card_accounts, .st-key-card_pnl {
        background: #11161d; border-color: #1f2833 !important; border-radius: 12px !important;
      }

      /* 卡片內容多時在卡片內捲動；各年度損益的合計行固定在底部 */
      .st-key-card_holdings, .st-key-card_feed { overflow-y: auto; }
      .st-key-card_chart { padding-bottom: 44px !important; } /* 拉伸高度只算繪圖區，X 軸文字畫在這段留白裡 */
      .st-key-card_pnl { overflow: hidden; }
      [data-testid="stLayoutWrapper"]:has(> .st-key-pnl_rows) { flex: 1 1 0; min-height: 0; }
      .st-key-pnl_rows { flex: 1 1 0; min-height: 0; overflow-y: auto; scrollbar-width: thin; }
      /* 視窗太矮或太窄（手機）：整頁捲動，卡片用固定高度 */
      .st-key-card_chart, .st-key-card_holdings, .st-key-card_pnl, .st-key-card_feed { flex: none !important; }
      /* 走勢圖用固定繪圖高度，卡片跟著內容長高，X 軸文字才不會掉到卡片外 */
      .st-key-card_chart { height: auto !important; } .st-key-card_holdings { height: 280px !important; }
      .st-key-card_pnl { height: 300px !important; } .st-key-card_feed { height: 260px !important; }
      /* 一頁式：主區塊填滿視窗高度，卡片依比例分配，整頁不捲動（桌面；手機也用，但一次只顯示一張卡片） */
      @media (min-height: 561px) and (min-width: 641px), (max-width: 640px) {
        .block-container { height: 100vh; height: 100dvh; box-sizing: border-box;
                           display: flex; flex-direction: column; }
        .block-container > [data-testid="stVerticalBlock"],
        [data-testid="stLayoutWrapper"]:has(.st-key-mm_body), [data-testid="stVerticalBlock"]:has(.st-key-mm_body),
        .st-key-mm_body, .st-key-mm_body > [data-testid="stLayoutWrapper"] { flex: 1 1 0; min-height: 0; }
        .st-key-mm_body > [data-testid="stLayoutWrapper"] > [data-testid="stHorizontalBlock"] { height: 100%; }
        .st-key-mm_body > [data-testid="stLayoutWrapper"] > [data-testid="stHorizontalBlock"]
          > [data-testid="stColumn"] { height: 100%; display: flex; flex-direction: column; }
        .st-key-mm_body > [data-testid="stLayoutWrapper"] > [data-testid="stHorizontalBlock"]
          > [data-testid="stColumn"] > [data-testid="stVerticalBlock"] { flex: 1 1 0; min-height: 0; }
        [data-testid="stLayoutWrapper"]:has(> .st-key-card_chart) { flex: 1.3 1 0; min-height: 0; }
        [data-testid="stLayoutWrapper"]:has(> .st-key-card_holdings) { flex: 1 1 0; min-height: 0; }
        [data-testid="stLayoutWrapper"]:has(> .st-key-card_pnl) { flex: 1.25 1 0; min-height: 0; }
        [data-testid="stLayoutWrapper"]:has(> .st-key-card_feed) { flex: 1 1 0; min-height: 0; }
        .st-key-card_chart, .st-key-card_holdings, .st-key-card_pnl, .st-key-card_feed {
          flex: 1 1 0 !important; min-height: 0; height: auto !important;
        }
        /* 走勢圖只拿卡片剩下的高度（手機標題列折成兩行時，圖不會被撐出卡片） */
        .st-key-card_chart [data-testid="stElementContainer"]:has([data-testid="stVegaLiteChart"]) {
          flex: 1 1 0; min-height: 0;
        }
      }
      /* 手機分頁列只在手機顯示 */
      @media (min-width: 641px) { .st-key-m_tab { display: none !important; } }
      /* 手機（寬度 640 以下）：一頁不捲動；頂列按鈕並排、主數字兩欄，卡片用底部分頁切換（顯示哪張見 mobile_tab_css） */
      @media (max-width: 640px) {
        .block-container { padding: 0.5rem 0.6rem 0.5rem !important; }
        /* 主區塊左右兩欄不堆疊：一次只會顯示其中一欄（另一欄由 mobile_tab_css 藏起來） */
        .st-key-mm_body > [data-testid="stLayoutWrapper"] > [data-testid="stHorizontalBlock"] {
          flex-wrap: nowrap !important;
        }
        .st-key-mm_body > [data-testid="stLayoutWrapper"] > [data-testid="stHorizontalBlock"]
          > [data-testid="stColumn"] {
          min-width: 0 !important; width: auto !important; flex: 1 1 0 !important;
        }
        .st-key-card_accounts { flex: none; }
        .st-key-mm_top [data-testid="stHorizontalBlock"],
        .st-key-card_pnl [data-testid="stHorizontalBlock"],
        .st-key-card_feed [data-testid="stHorizontalBlock"],
        .st-key-card_accounts [data-testid="stHorizontalBlock"] {
          flex-wrap: nowrap !important; gap: 0.4rem !important;
        }
        /* 列距要多 1rem：抵掉 Streamlit 文字區塊的 -1rem 下邊距，品牌列才不會壓到按鈕 */
        .st-key-mm_top [data-testid="stHorizontalBlock"] {
          flex-wrap: wrap !important; gap: 1.6rem 0.4rem !important;
        }
        .st-key-mm_top [data-testid="stColumn"], .st-key-card_pnl [data-testid="stColumn"],
        .st-key-card_feed [data-testid="stColumn"], .st-key-card_accounts [data-testid="stColumn"] {
          min-width: 0 !important; width: auto !important;
        }
        .st-key-mm_top [data-testid="stColumn"] { flex: 1 1 auto !important; }  /* 按鈕依字寬分配，字不換行 */
        .st-key-mm_top button p { white-space: nowrap; }
        .st-key-mm_top [data-testid="stColumn"]:first-child { flex: 1 1 100% !important; }
        /* 損益標題只佔字寬，分頁才放得下 */
        .st-key-card_pnl [data-testid="stColumn"]:first-child { flex: 0 0 auto !important; }
        .st-key-card_pnl [data-testid="stColumn"]:last-child { flex: 1 1 0 !important; }
        .mm-chip, .mm-st-extra { display: none !important; }
        .stButton button, [data-testid="stPopover"] button { padding: 0.2rem 0.35rem; font-size: 0.78rem; }

        .mm-kpi { grid-template-columns: repeat(2, minmax(0, 1fr));
                  grid-template-areas: "total total" "today ret" "cash dep" "mv mv"; }
        .mm-kpi > div { padding: 0.5rem 0.8rem; border-left: none !important; border-top: 1px solid #1f2833; }
        .mm-kpi > .mm-k-total { border-top: none; }
        .mm-kpi > .mm-k-ret, .mm-kpi > .mm-k-dep { border-left: 1px solid #1f2833 !important; }
        .mm-k-total { grid-area: total; } .mm-k-today { grid-area: today; } .mm-k-ret { grid-area: ret; }
        .mm-k-cash { grid-area: cash; } .mm-k-dep { grid-area: dep; } .mm-k-mv { grid-area: mv; }
        .mm-big { font-size: 1.6rem; } .mm-mid { font-size: 1.1rem; margin-top: 0.1rem; }
        .mm-lbl, .mm-sub { font-size: 0.72rem; }

        .st-key-card_holdings { overflow-x: auto; }
        .st-key-card_holdings .mm-t th:nth-child(2), .st-key-card_holdings .mm-t td:nth-child(2),
        .st-key-card_holdings .mm-t th:nth-child(3), .st-key-card_holdings .mm-t td:nth-child(3),
        .st-key-card_holdings .mm-t th:nth-child(8), .st-key-card_holdings .mm-t td:nth-child(8) { display: none; }
        .mm-t th, .mm-t td { padding: 6px 4px; font-size: 0.76rem; }
        .st-key-m_tab button p { white-space: nowrap; }
      }
      .mm-card { background: #11161d; border: 1px solid #1f2833; border-radius: 12px; padding: 0.75rem 1rem; }
      .mm-h { font-size: 0.9rem; font-weight: 600; margin: 0; }
      .mm-legend { font-size: 0.75rem; color: #8b97a6; margin-left: 0.8rem; }
      .mm-pill { font-size: 0.75rem; padding: 1px 8px; border-radius: 99px; background: #1a222c; margin-left: 0.6rem; }

      table.mm-t { width: 100%; border-collapse: collapse; }
      .mm-t th { font-weight: 500; color: #8b97a6; font-size: 0.75rem; text-align: right; padding: 6px 8px;
                 border-bottom: 1px solid #1f2833; white-space: nowrap; position: sticky; top: 0; background: #11161d; }
      .mm-t td { font-size: 0.82rem; padding: 7px 8px; border-bottom: 1px solid #161d26;
                 text-align: right; white-space: nowrap; }
      .mm-t th:first-child, .mm-t td:first-child { text-align: left; }
      .mm-bar { height: 7px; background: #1a222c; border-radius: 4px; }
      .mm-bar > div { height: 7px; border-radius: 4px; }
      .mm-yr { display: grid; grid-template-columns: 40px minmax(0, 1fr) 92px 52px; gap: 5px 8px;
               align-items: center; font-size: 0.78rem; margin-top: 0.45rem; }
      .mm-brk { display: grid; grid-template-columns: 64px minmax(0, 1fr) 84px; gap: 6px 10px; align-items: center;
                font-size: 0.78rem; margin-top: 0.5rem; }

      .mm-row { display: flex; align-items: center; gap: 0.6rem; padding: 7px 0; border-bottom: 1px solid #161d26; }
      .mm-tag { font-size: 0.7rem; padding: 1px 6px; border-radius: 4px; flex: none; }
      .mm-tag-buy { background: #3a1517; color: #ff8a8a; } .mm-tag-sell { background: #0f2e1e; color: #4fd68f; }
      .mm-tag-cash { background: #132538; color: #7cc4ff; }
      .mm-row-main { flex: 1; min-width: 0; font-size: 0.8rem;
                     white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
      .mm-row-sub { font-size: 0.7rem; color: #8b97a6; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
      .mm-acct { display: flex; justify-content: space-between; gap: 0.5rem;
                 font-size: 0.76rem; padding: 3px 0; white-space: nowrap; }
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
    # lazy：登入券商也放到背景同步裡做，第一次打開不用等登入
    return Tracker.from_settings(settings, get_storage(path), lazy=True)


storage = get_storage(str(settings.db_path))
tracker = get_tracker(str(settings.db_path))
st.session_state.setdefault("privacy", False)


# ---------------- 格式 ----------------
def privacy_on() -> bool:
    return bool(st.session_state.get("privacy"))


def money(v: Decimal | float | None, *, sign: bool = False) -> str:
    if privacy_on():
        return "••••••"
    if v is None:
        return "—"
    return f"{v:+,.0f}" if sign and v else f"{v:,.0f}"


def pct_text(v: Decimal | None) -> str:
    return "—" if v is None else f"{v:+.2f}%"


def tone(v: Decimal | float | None) -> str:
    """正數紅、負數綠、零或無值不上色（回傳 class 名稱）。"""
    if not v:
        return ""
    return "mm-up" if v > 0 else "mm-down"


def broker_label(name: str) -> str:
    return BROKER_LABELS.get(name, name)


def format_discount(d: Decimal) -> str:
    if d == Decimal(1):
        return "無折扣（牌告）"
    fold = (d * 10).normalize()
    text = str(int(fold)) if fold == fold.to_integral_value() else f"{fold:f}"
    return f"{text} 折"


def color_sign(v: object) -> str:
    if isinstance(v, int | float) and v:
        return f"color: {UP if v > 0 else DOWN}"
    return ""


def color_text_sign(v: object) -> str:
    """已格式化成文字的帶正負號數字（例如 "+15,333"）依正負上色。"""
    if isinstance(v, str) and v[:1] in "+-" and v.strip("+-0.,"):
        return f"color: {UP if v[0] == '+' else DOWN}"
    return ""


def html(body: str) -> None:
    st.markdown(body, unsafe_allow_html=True)


def sales_of(trades: list[Trade]) -> dict[tuple[str, str], Sale]:
    """每筆賣出的已實現損益；帳本不合理（超賣）時不顯示，錯誤由上方提示處理。"""
    try:
        return realized_by_trade(trades)
    except LedgerError:
        return {}


def sale_line(sale: Sale | None) -> str:
    """近期成交的賣出列：成交說明下方加一行已實現損益與報酬率。"""
    if sale is None:
        return ""
    pct = "" if sale.pnl_pct is None else f" · {pct_text(sale.pnl_pct)}"
    return (
        f"<div class='mm-n {tone(sale.pnl)}' style='font-size:0.72rem;margin-top:1px'>"
        f"已實現 {money(sale.pnl, sign=True)}{pct}</div>"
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


def flow_type_label(f: CashFlow) -> str:
    return "期初持股成本" if f.flow_id.startswith(OPENING_ID_PREFIX) else KIND_LABELS[f.kind]


def flow_amount(f: CashFlow) -> Decimal:
    """期初持股成本不動到現金，顯示它對本金的影響。"""
    return f.cash_change if f.cash_change else f.deposit_change


def _toggle_privacy() -> None:
    st.session_state["privacy"] = not st.session_state["privacy"]


def privacy_notice() -> bool:
    if privacy_on():
        st.info("隱私模式開啟中：關閉後才顯示明細金額。")
        return True
    return False


# ---------------- 彈出視窗 ----------------
def open_dialog(dialog: Callable[..., None], *args: object) -> None:
    """開視窗並記下來：視窗開著時背景同步完成也先不重畫，避免把輸入到一半的視窗關掉。

    視窗關掉會整頁重跑（on_dismiss），live_panel 開頭會清掉這個記號並顯示最新資料。
    """
    st.session_state["dialog_open"] = True
    dialog(*args)


@st.dialog("記一筆本金／股利", on_dismiss="rerun")
def cash_flow_dialog() -> None:
    st.caption("投入、提出現金，或補登股利與手續費退佣")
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
                st.rerun()
            except ValueError as e:
                st.error(str(e))


@st.dialog("全部成交", width="large", on_dismiss="rerun")
def trades_dialog() -> None:
    trades = list(reversed(storage.list_trades()))
    if not trades:
        st.info("還沒有成交紀錄。")
        return
    sales = sales_of(trades)
    names = storage.stock_names()
    f1, f2, f3 = st.columns([1.3, 1.6, 2.2], vertical_alignment="bottom")
    sel_broker = f1.selectbox(
        "券商",
        ["全部", *sorted({t.broker for t in trades})],
        format_func=lambda b: "全部券商" if b == "全部" else broker_label(b),
        key="trade_broker_filter",
    )
    sel_side = f2.segmented_control("買賣別", ["全部", "買進", "賣出"], default="全部", required=True, key="trade_side")
    sym = f3.text_input("股票代號", placeholder="例：2330", key="trade_symbol_filter").strip().upper()
    filtered = [
        t
        for t in trades
        if (sel_broker == "全部" or t.broker == sel_broker)
        and (sel_side == "全部" or (t.side is Side.BUY) == (sel_side == "買進"))
        and (not sym or sym in t.symbol.upper())
    ]
    buy_amt = sum((t.gross_amount for t in filtered if t.side is Side.BUY), Decimal(0))
    sell_amt = sum((t.gross_amount for t in filtered if t.side is Side.SELL), Decimal(0))
    costs = sum((t.fee + t.tax for t in filtered), Decimal(0))
    realized = sum((sales[k].pnl for t in filtered if (k := (t.broker, t.trade_id)) in sales), Decimal(0))
    st.caption(
        f"共 {len(filtered)} 筆 · 買進 {money(buy_amt)} · 賣出 {money(sell_amt)} · 手續費與交易稅 {money(costs)}"
        f" · 已實現損益 {money(realized, sign=True)}"
    )
    if not privacy_notice() and filtered:
        df = pd.DataFrame(
            [
                {
                    "時間": t.traded_at,
                    "券商": broker_label(t.broker),
                    "股票": t.symbol,
                    "股名": names.get(t.symbol, ""),
                    "買賣": "買進" if t.side is Side.BUY else "賣出",
                    "股數": t.quantity,
                    "價格": float(t.price),
                    "手續費": float(t.fee),
                    "交易稅": float(t.tax),
                    "現金變動": float(t.cash_change),
                    # 表格元件會把空值畫成 None，所以先轉成文字，買進列給空字串
                    "已實現損益": f"{sale.pnl:+,.0f}" if (sale := sales.get((t.broker, t.trade_id))) else "",
                    "報酬率%": f"{sale.pnl_pct:+.2f}" if sale and sale.pnl_pct is not None else "",
                    "來源": trade_source(t),
                }
                for t in filtered
            ]
        )
        styled = (
            df.style.map(lambda v: f"color: {UP if v == '買進' else DOWN}", subset=["買賣"])
            .map(color_sign, subset=["現金變動"])
            .map(color_text_sign, subset=["已實現損益", "報酬率%"])
        )
        st.dataframe(
            styled,
            hide_index=True,
            width="stretch",
            height=380,
            column_config={
                "時間": st.column_config.DatetimeColumn(format="YYYY/MM/DD HH:mm"),
                "股數": st.column_config.NumberColumn(format="localized"),
                "價格": st.column_config.NumberColumn(format="%.2f"),
                "手續費": st.column_config.NumberColumn(format="localized"),
                "交易稅": st.column_config.NumberColumn(format="localized"),
                "現金變動": st.column_config.NumberColumn(format="%+,.0f"),
                "已實現損益": st.column_config.TextColumn(
                    help="賣出淨收入 − 持有成本（含買賣手續費與交易稅）。先進先出：賣出先扣最早買進的那批；買進列空白"
                ),
                "報酬率%": st.column_config.TextColumn(help="已實現損益 ÷ 賣出部分的持有成本"),
                "來源": st.column_config.TextColumn(help="估算：今日即時成交，費用依費率估；對帳單：券商實際費用"),
            },
        )
    deletable = [t for t in trades if t.is_manual or t.is_opening]
    if deletable:
        with st.expander("刪除手動或期初持股紀錄"):
            pick = st.selectbox("選擇", deletable, format_func=trade_label, key="del_trade")
            st.caption("期初持股會連同本金一起刪；某券商期初持股全刪後，下次同步會自動重新匯入。")
            if st.button("刪除", key="del_trade_btn"):
                if pick.is_opening:
                    storage.delete_opening(pick.broker, pick.trade_id)
                else:
                    storage.delete_manual_trade(pick.broker, pick.trade_id)
                st.rerun()


@st.dialog("本金與股利", width="large", on_dismiss="rerun")
def flows_dialog(r: RefreshResult) -> None:
    flows = list(reversed(storage.list_cash_flows()))
    if r.pending_rebates:
        st.caption(
            "待退手續費折讓："
            + "；".join(
                f"{broker_label(p.broker)} {p.month} 手續費 {money(p.fee_total)} × {p.rate:.0%} ＝ "
                f"{money(p.amount)}（{p.pay_at:%m/%d} 退回）"
                for p in r.pending_rebates
            )
        )
    if not flows:
        st.info("還沒有本金異動，請按右上「＋ 本金／股利」新增。")
        return
    types = ["全部", "投入本金", "提出本金", "現金股利", "手續費退佣", "期初持股成本", "記帳前累計損益"]
    sel = st.selectbox("類型", types, key="flow_type_filter")
    filtered = [f for f in flows if sel == "全部" or flow_type_label(f) == sel]
    if not privacy_notice() and filtered:
        df = pd.DataFrame(
            [
                {
                    "日期": f.occurred_at.date(),
                    "類型": flow_type_label(f),
                    "金額": float(flow_amount(f)),
                    "備註": f.note,
                }
                for f in filtered
            ]
        )
        st.dataframe(
            df.style.map(color_sign, subset=["金額"]),
            hide_index=True,
            width="stretch",
            height=360,
            column_config={
                "日期": st.column_config.DateColumn(format="YYYY/MM/DD"),
                "金額": st.column_config.NumberColumn(format="%+,.0f"),
            },
        )
    deletable = [
        f for f in flows if not f.flow_id.startswith((AUTO_REBATE_PREFIX, OPENING_ID_PREFIX, PRESTART_GAIN_ID))
    ]
    if deletable:
        with st.expander("刪除本金異動"):
            pick = st.selectbox(
                "選擇",
                deletable,
                key="del_flow",
                format_func=lambda f: f"{f.occurred_at:%Y-%m-%d} {KIND_LABELS[f.kind]} {f.amount:,.0f} {f.note}",
            )
            st.caption(
                "自動折讓依成交重算、期初持股成本跟著持股、記帳前累計損益由歷年明細匯入產生，這三種不能在這裡刪。"
            )
            if st.button("刪除", key="del_flow_btn"):
                storage.delete_cash_flow(pick.flow_id)
                st.rerun()


@st.dialog("排程設定", on_dismiss="rerun")
def schedule_dialog() -> None:
    st.caption(
        "每日自動同步：時間到就在背景查一次成交、庫存與報價，並記下總價值（只讀、不下單）；那時沒開機，開機後補跑一次。"
    )
    sched = WindowsTaskScheduler()
    try:
        status = sched.status()
    except SchedulerError as e:
        st.warning(str(e))
        return
    cfg = status.config
    last = f"{status.last_run:%m/%d %H:%M}・{result_text(status.last_result)}" if status.last_run else "尚未執行過"
    nxt = f"{status.next_run:%m/%d %H:%M}" if status.next_run and cfg.enabled else "—"
    state = "" if cfg.enabled else "（已停用）"
    current = describe(cfg) if cfg.times else "沒有設定時間"
    st.markdown(f"目前：**{current}**{state}  \n上次執行 {last}・下次 {nxt}")
    if status.other_triggers:
        st.caption(f"這個工作另有 {status.other_triggers} 個不是「每週」的觸發條件，儲存後會換成下面的設定。")
    with st.form("schedule_form", border=False):
        enabled = st.toggle("啟用每日自動同步", value=cfg.enabled)
        days = st.pills(
            "星期",
            list(range(7)),
            selection_mode="multi",
            default=list(cfg.weekdays) or [0, 1, 2, 3, 4],
            format_func=lambda d: WEEKDAY_LABELS[d],
        )
        times_text = st.text_input(
            "時間（24 小時制，多個用逗號分隔）",
            value=", ".join(f"{x:%H:%M}" for x in cfg.times) or "14:00",
            placeholder="例：09:30, 14:00",
        )
        st.caption("建議至少留一個 13:30 收盤後的時間，走勢圖才會記到當天收盤的總價值。")
        if st.form_submit_button("儲存", type="primary", width="stretch"):
            try:
                saved = sched.apply(make_config(enabled, parse_times(times_text), days or []))
                nxt = f"{saved.next_run:%m/%d %H:%M}" if saved.next_run and saved.config.enabled else "—"
                off = "" if saved.config.enabled else "（已停用）"
                st.success(f"已更新：{describe(saved.config)}{off}・下次 {nxt}")
            except (ValueError, SchedulerError) as e:
                st.error(str(e))
    st.caption(
        f"儀表板開著時，另外每 {settings.sync_seconds // 60} 分鐘自動更新一次（在 .env 的 MYMONEY_SYNC_SECONDS 修改）。"
    )


@st.dialog("帳戶與對帳", width="large", on_dismiss="rerun")
def accounts_dialog(r: RefreshResult) -> None:
    quote_name = QUOTE_LABELS.get(settings.quote_source, settings.quote_source)
    st.caption(
        f"報價：{quote_name} · 每 {settings.sync_seconds // 60} 分鐘自動同步 · "
        f"走勢每 {settings.snapshot_seconds} 秒記一筆 · 不顯示帳號與憑證路徑"
    )
    rows = []
    for b in settings.brokers:
        fee_cfg = settings.fees_for(b)
        done = storage.finalized_through(b)
        rows.append(
            {
                "券商": broker_label(b),
                "手續費折扣": format_discount(fee_cfg.discount),
                "折讓模式": f"月退（每月 {fee_cfg.rebate_day} 日）" if fee_cfg.monthly_rebate else "日扣",
                "最低手續費": f"整股 {fee_cfg.min_fee} / 零股 {fee_cfg.min_fee_odd} 元",
                "對帳單已定稿至": done.isoformat() if done else "尚未定稿",
            }
        )
    st.dataframe(pd.DataFrame(rows), hide_index=True, width="stretch")

    st.markdown("**帳本與券商庫存核對**")
    if r.holdings_checked_at is None:
        st.info("尚未向券商查詢庫存，請按右上「立即更新」。")
    elif not r.holdings_diffs:
        st.success(f"帳本持股股數與券商庫存一致（{r.holdings_checked_at:%m/%d %H:%M} 核對）。")
    else:
        st.warning("帳本股數與券商庫存不一致，請確認是否有未記的配股、匯撥或成交。")
        names = storage.stock_names()
        st.dataframe(
            pd.DataFrame(
                [
                    {
                        "券商": broker_label(d.broker),
                        "股票": d.symbol,
                        "股名": names.get(d.symbol, ""),
                        "帳本股數": d.ledger_qty,
                        "券商庫存": d.broker_qty,
                        "差額（券商 − 帳本）": d.broker_qty - d.ledger_qty,
                    }
                    for d in r.holdings_diffs
                ]
            ),
            hide_index=True,
            width="stretch",
            column_config={
                "帳本股數": st.column_config.NumberColumn(format="localized"),
                "券商庫存": st.column_config.NumberColumn(format="localized"),
                "差額（券商 − 帳本）": st.column_config.NumberColumn(format="%+,.0f"),
            },
        )
    plans = [] if tracker.syncing else tracker.opening_plans()  # 同步中可能正在自動匯入，先不提供
    if plans:
        st.info(f"偵測到 {len(plans)} 檔可補匯入的期初持股（以券商平均成本轉入，不影響剩餘資金）。")
        if st.button("補匯入期初持股", type="primary", key="import_opening_btn"):
            tracker.import_opening(plans)
            st.rerun()
    st.caption(
        "只查詢、不下單：本系統只做登入、查成交、查庫存、讀對帳單與取公開報價；帳號、密碼與憑證只放在本機 .env。"
    )


# ---------------- 提醒 ----------------
def notify_sync_result() -> None:
    """同步的好消息用 toast 通知；每次同步在同一個頁面只通知一次，打開頁面之前就完成的不通知。"""
    r = tracker.last_result
    done = r.as_of if r is not None else None
    if st.session_state.setdefault("notified_sync", done) == done or r is None:
        return
    st.session_state["notified_sync"] = done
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


def collect_alerts(r: RefreshResult) -> list[tuple[str, str]]:
    """需要注意的事（標題, 內容），收進提醒清單。"""
    alerts = [("同步警告", w) for w in r.warnings]
    for d in r.holdings_diffs:
        alerts.append(
            (
                "庫存不一致",
                f"{broker_label(d.broker)} {d.symbol}：帳本 {d.ledger_qty:,} 股／券商 {d.broker_qty:,} 股"
                "（可能有配股、匯撥或漏記）",
            )
        )
    s = r.snapshot
    if s is not None:
        if not storage.list_cash_flows():
            alerts.append(("還沒有輸入本金", "請按右上「＋ 本金／股利」輸入交割戶現在的現金。"))
        elif s.cash < 0:
            alerts.append(("剩餘資金是負數", "本金可能少記了，或有成交重複。"))
        if s.missing_quotes and r.last_sync_at is not None:  # 第一次同步完成前本來就沒有報價
            alerts.append(("取不到報價", f"暫以成本計算市值：{'、'.join(s.missing_quotes)}"))
    return alerts


# ---------------- 畫面區塊 ----------------
def top_bar(r_holder: dict) -> bool:
    """畫頂列，回傳是否按了「立即更新」。狀態文字在同步後才填入。"""
    c_brand, c_alert, c_priv, c_sync, c_add = st.container(key="mm_top").columns(
        [6.2, 1.15, 0.8, 1.0, 1.35], vertical_alignment="center", gap="small"
    )
    r_holder["status"] = c_brand.empty()
    r_holder["alerts"] = c_alert.empty()
    c_priv.button(
        "顯示" if privacy_on() else "隱私",
        key="toggle_privacy",
        width="stretch",
        help="隱藏或顯示畫面上的金額",
        on_click=_toggle_privacy,
    )
    force = c_sync.button("立即更新", key="refresh_btn", width="stretch", help="向券商查成交、庫存，並更新報價")
    if c_add.button("＋ 本金／股利", key="open_cash_modal", type="primary", width="stretch"):
        open_dialog(cash_flow_dialog)
    return force


def render_status(slot, r: RefreshResult, syncing: bool) -> None:
    synced = f"同步 {r.last_sync_at:%m/%d %H:%M}" if r.last_sync_at else "尚未同步"
    if syncing:
        hint = "同步中…" if r.last_sync_at else "同步中…持股暫以成本計"
        synced = f"<span style='color:{ACCENT}' data-metric='syncing'>{hint}</span>"
    brokers = "".join(
        f"<span class='mm-st-extra'><span class='mm-down'>●</span> {escape(broker_label(b))}</span>"
        for b in settings.brokers
    )
    quote = QUOTE_LABELS.get(settings.quote_source, settings.quote_source)
    slot.markdown(
        "<div class='mm-top'>"
        "<div class='mm-logo'><svg width='17' height='17' viewBox='0 0 24 24' fill='none' aria-hidden='true'>"
        "<path d='M4 16l5.5-5.5 4 4L20 7M16 7h4v4' stroke='#0b0f14' stroke-width='2.6' stroke-linecap='round' "
        "stroke-linejoin='round'/></svg></div>"
        "<span class='mm-brand'>我的錢</span><span class='mm-chip'>唯讀 · 不下單</span>"
        f"<span class='mm-status mm-n'>{brokers}<span>{synced}</span>"
        f"<span class='mm-st-extra'>{escape(quote)}</span>"
        f"<span class='mm-st-extra'>每 {settings.sync_seconds // 60} 分鐘自動更新</span></span></div>",
        unsafe_allow_html=True,
    )


def render_alerts(slot, alerts: list[tuple[str, str]]) -> None:
    with slot.container():
        with st.popover(f"{len(alerts)} 則提醒" if alerts else "無提醒", width="stretch"):
            if not alerts:
                st.caption("目前沒有需要注意的事。")
            for title, body in alerts:
                st.markdown(f"**{title}**  \n{body}")


def today_change(s: PortfolioSnapshot, r: RefreshResult) -> tuple[Decimal, Decimal | None] | None:
    """今日損益；第一次同步完成前沒有報價（市值暫用成本），算出來會是假的漲跌，先不顯示。"""
    if r.last_sync_at is None:
        return None
    return change_since_previous_day(storage.daily_equity(), r.as_of.date(), s.total_equity, s.net_deposit)


def kpi_row(s: PortfolioSnapshot, r: RefreshResult) -> None:
    eq = s.total_equity

    def share(v: Decimal) -> str:
        return f"{v / eq * 100:.1f}%" if eq > 0 else "—"

    month_rebate = rebate_for_month(r.pending_rebates, r.as_of)
    today = today_change(s, r)
    if today is None:
        today_val, today_tone = "—", ""
        today_sub = "需要前一天的紀錄" if r.last_sync_at else "同步完成後顯示"
    else:
        today_val, today_sub, today_tone = money(today[0], sign=True), pct_text(today[1]), tone(today[0])
    ret_tone = tone(s.total_return)
    deposit_sub = "歷年投入 − 提出" if s.prestart_gain else "投入 − 提出 ＋ 期初持股"
    html(
        "<div class='mm-kpi mm-n'>"
        "<div class='mm-k-total'><div class='mm-lbl'>總價值（含待退折讓）</div>"
        "<div style='display:flex;align-items:baseline;gap:1rem;flex-wrap:wrap'>"
        f"<span class='mm-big' data-metric='total_equity'>{money(eq)}</span>"
        f"<span class='mm-sub' style='line-height:1.3'>不含本月折讓<br><span style='color:#c3ccd7;font-size:0.9rem' "
        f"data-metric='equity_ex_month_rebate'>{money(eq - month_rebate)}</span></span></div>"
        "</div>"
        f"<div class='mm-k-today'><div class='mm-lbl'>今日損益</div>"
        f"<div class='mm-mid {today_tone}' data-metric='today_change'>{today_val}"
        f"</div><div class='mm-sub {today_tone}'>{today_sub}</div></div>"
        f"<div class='mm-k-ret'><div class='mm-lbl'>總損益</div>"
        f"<div class='mm-mid {ret_tone}' data-metric='total_return'>{money(s.total_return, sign=True)}"
        f"</div><div class='mm-sub {ret_tone}'>{pct_text(s.total_return_pct)}（對本金）</div></div>"
        f"<div class='mm-k-cash'><div class='mm-lbl'>剩餘資金</div>"
        f"<div class='mm-mid' data-metric='cash'>{money(s.cash)}</div>"
        f"<div class='mm-sub'>已扣待退折讓 · {share(s.cash)}</div></div>"
        f"<div class='mm-k-mv'><div class='mm-lbl'>持股市值</div>"
        f"<div class='mm-mid' data-metric='market_value'>{money(s.market_value)}"
        f"</div><div class='mm-sub' title='持股市值占總價值 {share(s.market_value)}'>投入成本 "
        f"<span style='color:#c3ccd7' data-metric='stock_cost'>{money(s.stock_cost)}</span>"
        f" · {len(s.positions)} 檔</div></div>"
        f"<div class='mm-k-dep'><div class='mm-lbl'>本金</div>"
        f"<div class='mm-mid' data-metric='net_deposit'>{money(s.net_deposit)}"
        f"</div><div class='mm-sub'>{deposit_sub}</div></div>"
        "</div>"
    )


def equity_chart(df: pd.DataFrame) -> alt.LayerChart:
    long = df.melt(id_vars="日期", value_vars=list(SERIES), var_name="項目", value_name="金額")
    lo, hi = float(long["金額"].min()), float(long["金額"].max())
    pad = max((hi - lo) * 0.15, hi * 0.002, 1.0)
    scale = alt.Scale(domain=[lo - pad, hi + pad], clamp=True)
    color = alt.Color("項目:N", scale=alt.Scale(domain=list(SERIES), range=list(SERIES.values())), legend=None)
    # 天數少時直接以每個紀錄日當刻度，避免同一天出現好幾個刻度；跨很多月時改顯示年月
    days = [d.to_pydatetime() for d in df["日期"]]
    fmt = "%Y/%m" if (days[-1] - days[0]).days > 200 else "%m/%d"
    ticks = alt.Axis(format=fmt, title=None, grid=False, labelColor=MUTED, tickCount=6)
    if len(days) <= 8:
        ticks = alt.Axis(format=fmt, title=None, grid=False, labelColor=MUTED, values=days)
    x = alt.X("日期:T", axis=ticks)
    y = alt.Y(
        "金額:Q",
        scale=scale,
        axis=alt.Axis(
            format=",.0f",
            labels=not privacy_on(),
            title=None,
            gridColor="#1a222c",
            domain=False,
            ticks=False,
            labelColor=MUTED,
        ),
    )
    base = alt.Chart(long).encode(x=x, y=y, color=color)
    hover = alt.selection_point(nearest=True, on="pointerover", fields=["日期"], empty=False, clear="pointerout")
    area = alt.Chart(df).mark_area(color=LINE, opacity=0.12).encode(x="日期:T", y=alt.Y("總價值:Q", scale=scale))
    line = base.mark_line(strokeCap="round", strokeJoin="round").encode(
        strokeWidth=alt.condition(alt.datum["項目"] == "總價值", alt.value(2.2), alt.value(1.6)),
        strokeDash=alt.condition(alt.datum["項目"] == "本金", alt.value([6, 4]), alt.value([1, 0])),
    )
    dots = base.mark_point(size=55, filled=True, opacity=1).encode(
        opacity=alt.value(1) if len(df) < 2 else alt.condition(hover, alt.value(1), alt.value(0))
    )
    tips: list[alt.Tooltip] = [alt.Tooltip("日期:T", format="%Y/%m/%d")]
    if not privacy_on():
        tips += [alt.Tooltip(f"{k}:Q", format=",.0f") for k in ("總價值", "本金", "剩餘資金", "持股市值")]
    rule = (
        alt.Chart(df)
        .mark_rule(color="#475569", strokeWidth=1)
        .encode(x="日期:T", opacity=alt.condition(hover, alt.value(1), alt.value(0)), tooltip=tips)
        .add_params(hover)
    )
    return (area + line + dots + rule).configure(background="transparent").configure_view(strokeWidth=0)


def chart_card(today: datetime) -> None:
    with st.container(border=True, key="card_chart"):
        custom = st.session_state.get("chart_range") == CUSTOM_RANGE
        if custom:  # 自訂區間：標題列多一格放日期選擇
            h_left, h_date, h_right = st.columns([2.3, 1.4, 2], vertical_alignment="center")
        else:
            h_left, h_right = st.columns([3, 2], vertical_alignment="center")
        rng = h_right.segmented_control(
            "期間", CHART_RANGES, default="1M", required=True, key="chart_range", label_visibility="collapsed"
        )
        rows = tracker.full_daily()
        if rng == "今年":
            rows = [row for row in rows if row[0].year == today.year]
        elif rng in ("1M", "3M"):
            since = today.date() - timedelta(days=30 if rng == "1M" else 91)
            rows = [row for row in rows if row[0] >= since]
        elif rng == CUSTOM_RANGE and custom:
            first = rows[0][0] if rows else today.date()
            picked = h_date.date_input(
                "自訂區間",
                value=(max(first, today.date() - timedelta(days=182)), today.date()),
                min_value=first,
                max_value=today.date(),
                format="YYYY/MM/DD",
                key="chart_custom",
                label_visibility="collapsed",
            )
            # 只選了開始日（還在挑結束日）時，先畫到今天
            start = picked[0] if picked else first
            end = picked[1] if len(picked) > 1 else today.date()
            rows = [row for row in rows if start <= row[0] <= end]
        legend = (
            f"<span class='mm-legend'><span style='display:inline-block;width:14px;border-top:2px solid {LINE};"
            f"vertical-align:middle'></span> 總價值　<span style='display:inline-block;width:14px;"
            f"border-top:2px dashed {ACCENT};vertical-align:middle'></span> 本金</span>"
        )
        pill = ""
        if rows and rows[0][2] is None:
            legend += "<span class='mm-legend'>記帳前以成本計</span>"
        if rows:
            pts = [(d, dep, eq) for d, dep, _c, _m, eq in rows]
            gain, gpct = weighted_gain(pts[0], pts[1:], pts[-1])
            pill = f"<span class='mm-pill mm-n {tone(gain)}'>期間損益 {money(gain, sign=True)} {pct_text(gpct)}</span>"
        h_left.markdown(f"<span class='mm-h'>總價值走勢</span>{legend}{pill}", unsafe_allow_html=True)
        if not rows:
            st.caption("這段期間還沒有走勢紀錄；每次同步後會記一筆，每天取最後一筆畫圖。")
            return
        df = pd.DataFrame(
            [(d, float(a), _num(c), _num(m), float(e)) for d, a, c, m, e in rows],
            columns=["日期", "本金", "剩餘資金", "持股市值", "總價值"],
        )
        df["日期"] = pd.to_datetime(df["日期"])
        st.altair_chart(equity_chart(df), width="stretch", height="stretch")  # 高度隨卡片（視窗）伸縮


def _num(v: Decimal | None) -> float | None:
    return None if v is None else float(v)


def holdings_card(s: PortfolioSnapshot) -> None:
    with st.container(border=True, key="card_holdings"):
        html(
            f"<span class='mm-h'>持股</span><span class='mm-legend mm-n'>{len(s.positions)} 檔 · "
            f"投入成本 {money(s.stock_cost)}"
            f" · 未實現 <span class='{tone(s.unrealized_pnl)}'>{money(s.unrealized_pnl, sign=True)}</span></span>"
        )
        if not s.positions:
            st.caption("目前沒有持股。")
            return
        eq = s.total_equity
        names = storage.stock_names()  # 剛啟動還沒有報價時，先用存下來的股名
        body = []
        for p in sorted(s.positions, key=lambda p: p.market_value or p.cost_basis, reverse=True):
            mv = p.market_value if p.market_value is not None else p.cost_basis
            ret = None if p.unrealized_pnl is None or not p.cost_basis else p.unrealized_pnl / p.cost_basis * 100
            price = "—" if p.market_price is None else f"{p.market_price:,.2f}"
            buy = "—" if p.buy_price is None else f"{p.buy_price:,.2f}"
            name = p.name or names.get(p.symbol, "")
            body.append(
                f"<tr><td>{escape(p.symbol)} <span class='mm-muted'>{escape(name)}</span></td>"
                f"<td>{'••••' if privacy_on() else f'{p.quantity:,}'}</td><td>{buy}</td><td>{p.avg_cost:,.2f}</td>"
                f"<td>{price}</td>"
                f"<td>{money(mv)}</td><td class='{tone(p.unrealized_pnl)}'>{money(p.unrealized_pnl, sign=True)}</td>"
                f"<td class='{tone(ret)}'>{pct_text(ret)}</td>"
                f"<td>{(mv / eq * 100 if eq > 0 else Decimal(0)):.1f}%</td></tr>"
            )
        html(
            "<table class='mm-t mm-n'><thead><tr><th>股票</th><th>股數</th>"
            "<th title='買進成交價的平均，不含手續費'>買進價</th>"
            "<th title='含買進手續費的每股成本，未實現損益以此計算'>成本價</th><th>現價</th><th>市值</th>"
            f"<th>未實現</th><th>報酬率</th><th>占比</th></tr></thead><tbody>{''.join(body)}</tbody></table>"
        )


def _bar_rows(items: list[tuple[str, Decimal]]) -> str:
    peak = max((abs(v) for _, v in items), default=Decimal(0)) or Decimal(1)
    return "".join(
        f"<span class='mm-muted'>{label}</span>"
        f"<div class='mm-bar'><div style='width:{float(abs(v) / peak * 100):.1f}%;"
        f"background:{UP if v > 0 else DOWN}'></div></div>"
        f"<span class='mm-n {tone(v)}' style='text-align:right'>{money(v, sign=True)}</span>"
        for label, v in items
    )


def _total_line(s: PortfolioSnapshot, label: str) -> str:
    return (
        "<div class='mm-n' style='display:flex;justify-content:space-between;border-top:1px solid #1f2833;"
        f"margin-top:8px;padding-top:6px;font-size:0.82rem'><span>{label}</span>"
        f"<b class='{tone(s.total_return)}' data-metric='total_return_sum'>{money(s.total_return, sign=True)}</b></div>"
    )


def yearly_html(
    s: PortfolioSnapshot, years: list[YearGain], today: tuple[Decimal, Decimal | None] | None
) -> tuple[str, str]:
    """回傳（可捲動的年度列, 固定在底部的合計與說明）；年度再多也只在卡片內捲動。"""
    items = [("今日", today[0], today[1], "pnl_today")] if today else []
    items += [(str(y.year), y.gain, y.pct, f"pnl_{y.year}") for y in years]
    return _gain_rows(items), f"{_total_line(s, '各年合計＝總損益')}{_prestart_note(s)}"


def monthly_html(s: PortfolioSnapshot, year: YearGain, months: list[MonthGain]) -> tuple[str, str]:
    """選定年份的各月損益（新到舊）；底部是該年合計，等於「各年度」那一年的損益。"""
    rows = _gain_rows([(f"{m.month}月", m.gain, m.pct, f"pnl_{m.year}_{m.month:02d}") for m in months])
    total = (
        "<div class='mm-n' style='display:flex;justify-content:space-between;border-top:1px solid #1f2833;"
        f"margin-top:8px;padding-top:6px;font-size:0.82rem'><span>{year.year} 年合計</span>"
        f"<b class='{tone(year.gain)}' data-metric='pnl_month_total'>{money(year.gain, sign=True)}"
        f" <span style='font-size:0.72rem;font-weight:400'>{pct_text(year.pct)}</span></b></div>"
    )
    return rows, f"{total}{_prestart_note(s)}"


def _gain_rows(items: list[tuple[str, Decimal, Decimal | None, str]]) -> str:
    """（標題, 損益, 報酬率, data-metric 名稱）畫成長條列；長條長度以最大的絕對值為滿格。"""
    peak = max((abs(v) for _, v, _, _ in items), default=Decimal(0)) or Decimal(1)
    return (
        "<div class='mm-yr'>"
        + "".join(
            f"<span class='mm-muted'>{label}</span>"
            f"<div class='mm-bar'><div style='width:{float(abs(v) / peak * 100):.1f}%;"
            f"background:{UP if v > 0 else DOWN}'></div></div>"
            f"<span class='mm-n {tone(v)}' style='text-align:right' data-metric='{metric}'>{money(v, sign=True)}</span>"
            f"<span class='mm-n {tone(pct)}' style='text-align:right;font-size:0.72rem'>{pct_text(pct)}</span>"
            for label, v, pct, metric in items
        )
        + "</div>"
    )


def _prestart_note(s: PortfolioSnapshot) -> str:
    if not s.prestart_gain:
        return ""
    return (
        "<div class='mm-muted' style='margin-top:4px;font-size:0.68rem'>"
        "開始記帳前以成本計（已實現＋股利＋折讓等），之後含未實現</div>"
    )


def breakdown_html(s: PortfolioSnapshot, r: RefreshResult) -> tuple[str, str]:
    items: list[tuple[str, Decimal]] = [
        ("未實現", s.unrealized_pnl),
        ("已實現", s.realized_pnl),
        ("現金股利", s.dividend_income),
        ("待退折讓", s.rebate_receivable),
        ("已收退佣", s.fee_rebates),
    ]
    if s.prestart_gain:
        items.append(("記帳前", s.prestart_gain))
    other = s.total_return - sum((v for _, v in items), Decimal(0))
    if other:
        items.append(("其他差額", other))
    pending = "　".join(
        f"{escape(broker_label(p.broker))} {p.month[5:]} 月 {money(p.amount)}（{p.pay_at:%m/%d} 退）"
        for p in r.pending_rebates
    )
    pending_html = (
        f"<div class='mm-n mm-muted' style='margin-top:6px;font-size:0.7rem'>待退：{pending}</div>" if pending else ""
    )
    return f"<div class='mm-brk'>{_bar_rows(items)}</div>", f"{_total_line(s, '合計＝總損益')}{pending_html}"


def pnl_card(s: PortfolioSnapshot, r: RefreshResult) -> None:
    with st.container(border=True, key="card_pnl"):
        h_title, h_tab = st.columns([1, 2.2], vertical_alignment="center")
        h_title.markdown("<span class='mm-h'>損益</span>", unsafe_allow_html=True)
        tab = h_tab.segmented_control(
            "損益", PNL_TABS, default=PNL_TABS[0], required=True, key="pnl_tab", label_visibility="collapsed"
        )
        if tab == PNL_TABS[0]:
            body, foot = yearly_html(s, tracker.yearly_gains(s), today_change(s, r))
        elif tab == PNL_TABS[1]:
            years = {y.year: y for y in tracker.yearly_gains(s)}  # 新到舊，預設今年
            # 年份放在分頁下方自己一列：標題列太窄，放同一列會擠到分頁按鈕
            pick = st.selectbox(
                "年份",
                list(years),
                format_func=lambda y: f"{y} 年",
                key="pnl_year",
                label_visibility="collapsed",
                width=120,
            )
            body, foot = monthly_html(s, years[pick], tracker.monthly_gains(s, pick))
        else:
            body, foot = breakdown_html(s, r)
        with st.container(key="pnl_rows"):
            html(body)
        html(foot)


def feed_card(s: PortfolioSnapshot, r: RefreshResult) -> None:
    with st.container(border=True, key="card_feed"):
        h_tab, h_all = st.columns([3.2, 1], vertical_alignment="center")
        tab = h_tab.segmented_control(
            "動態", FEED_TABS, default=FEED_TABS[0], required=True, key="feed_tab", label_visibility="collapsed"
        )
        if h_all.button("全部", key="open_feed_all", width="stretch"):
            if tab == FEED_TABS[0]:
                open_dialog(trades_dialog)
            else:
                open_dialog(flows_dialog, r)
        names = storage.stock_names()
        items = []
        if tab == FEED_TABS[0]:
            trades = storage.list_trades()
            sales = sales_of(trades)
            for t in list(reversed(trades))[:FEED_LIMIT]:
                buy = t.side is Side.BUY
                items.append(
                    (
                        f"<span class='mm-tag {'mm-tag-buy' if buy else 'mm-tag-sell'}'>{'買' if buy else '賣'}</span>",
                        f"{escape(t.symbol)} {escape(names.get(t.symbol, ''))} · "
                        f"{'••••' if privacy_on() else f'{t.quantity:,}'} 股",
                        f"{t.traded_at:%m/%d %H:%M} · {escape(broker_label(t.broker))} · @{t.price:,.2f} · "
                        f"{trade_source(t)}",
                        money(t.cash_change, sign=True),
                        sale_line(sales.get((t.broker, t.trade_id))),
                    )
                )
        else:
            for f in list(reversed(storage.list_cash_flows()))[:FEED_LIMIT]:
                tag = "期初" if f.flow_id.startswith(OPENING_ID_PREFIX) else KIND_TAGS[f.kind]
                items.append(
                    (
                        f"<span class='mm-tag mm-tag-cash'>{tag}</span>",
                        escape(f.note or flow_type_label(f)),
                        f"{f.occurred_at:%Y/%m/%d}",
                        money(flow_amount(f), sign=True),
                        "",
                    )
                )
        if not items:
            st.caption("還沒有紀錄。")
            return
        html(
            "".join(
                f"<div class='mm-row'>{tag}<div style='flex:1;min-width:0'><div class='mm-row-main'>{title}</div>"
                f"<div class='mm-row-sub mm-n'>{sub}</div>{extra}</div>"
                f"<span class='mm-n' style='font-size:0.8rem'>{amt}</span>"
                "</div>"
                for tag, title, sub, amt, extra in items
            )
        )


def accounts_card(r: RefreshResult) -> None:
    with st.container(border=True, key="card_accounts"):
        h_title, h_sched, h_btn = st.columns([2.4, 1, 1], vertical_alignment="center")
        h_title.markdown("<span class='mm-h'>帳戶與對帳</span>", unsafe_allow_html=True)
        if h_sched.button("排程", key="open_schedule", width="stretch", help="設定每天自動同步的時間"):
            open_dialog(schedule_dialog)
        if h_btn.button("明細", key="open_accounts", width="stretch"):
            open_dialog(accounts_dialog, r)
        diff_by_broker: dict[str, int] = {}
        for d in r.holdings_diffs:
            diff_by_broker[d.broker] = diff_by_broker.get(d.broker, 0) + 1
        lines = []
        for b in settings.brokers:
            fee_cfg = settings.fees_for(b)
            done = storage.finalized_through(b)
            if r.holdings_checked_at is None:
                recon = "<span style='color:#f5b544'>尚未核對</span>"
            elif diff_by_broker.get(b):
                recon = f"<span style='color:#f5b544'>差 {diff_by_broker[b]} 筆</span>"
            else:
                recon = "<span class='mm-down'>庫存相符</span>"
            final = f"定稿至 {done:%m/%d}" if done else "尚未定稿"
            lines.append(
                f"<div class='mm-acct'><span><span class='mm-down'>●</span> {escape(broker_label(b))}　"
                f"<span class='mm-muted'>{format_discount(fee_cfg.discount)} · "
                f"{'月退' if fee_cfg.monthly_rebate else '日扣'}</span></span>"
                f"<span class='mm-muted mm-n'>{final} · {recon}</span></div>"
            )
        html("".join(lines) or "<div class='mm-row-sub'>尚未設定券商</div>")


# ---------------- 主畫面 ----------------
def mobile_tab_css(tab: str) -> str:
    """手機（寬度 640 以下）只顯示目前分頁的卡片，另一欄整欄藏起來；桌面不受影響。"""
    show = MOBILE_CARDS.get(tab, MOBILE_CARDS[MOBILE_TABS[0]])
    hide = [c for c in MOBILE_CARDS.values() if c != show]
    rules = [f'[data-testid="stLayoutWrapper"]:has(> .st-key-{c})' for c in hide]
    # 左欄放走勢、持股，右欄放損益、紀錄、帳戶：整欄都沒有要顯示的卡片就藏起來
    other = "card_pnl" if show in ("card_chart", "card_holdings") else "card_chart"
    rules.append(f'.st-key-mm_body [data-testid="stColumn"]:has(.st-key-{other})')
    kpi = ""
    if tab != MOBILE_TABS[0]:  # 不是總覽：主數字只留總價值、今日損益、總損益
        rules.append(".mm-k-cash, .mm-k-dep, .mm-k-mv")
        kpi = '.mm-kpi { grid-template-areas: "total total" "today ret"; }'
    return f"<style>@media (max-width: 640px) {{ {', '.join(rules)} {{ display: none !important; }} {kpi} }}</style>"


def watch_sync() -> None:
    """同步期間每隔幾秒執行一次：背景同步完成就重畫整頁；有視窗開著時等視窗關掉再說。"""
    if not tracker.syncing and not st.session_state.get("dialog_open"):
        st.rerun()


@st.fragment(run_every=settings.sync_seconds)
def live_panel() -> None:
    """先用資料庫畫出全部內容，券商與報價在背景查，查完再重畫（查詢可能要一兩分鐘，不能讓畫面空著）。"""
    st.session_state["dialog_open"] = False
    slots: dict = {}
    force = top_bar(slots)
    tracker.start_sync(force=force)
    syncing = tracker.syncing  # 先記下來：畫到一半才同步完的話，最後的 watch_sync 會馬上重畫
    r = tracker.view()
    render_status(slots["status"], r, syncing)
    render_alerts(slots["alerts"], collect_alerts(r))
    notify_sync_result()
    if syncing:
        st.fragment(watch_sync, run_every=SYNC_POLL_SECONDS)()
    if r.ledger_error:
        st.error(f"帳本計算失敗：{r.ledger_error}", icon="⛔")
    s = r.snapshot
    if s is None:
        return
    st.html(mobile_tab_css(st.session_state.get("m_tab", MOBILE_TABS[0])))  # 只有 style，不佔版面
    kpi_row(s, r)
    with st.container(key="mm_body"):  # 一頁式：這一區填滿視窗剩下的高度（見 CSS）
        left, right = st.columns([2.55, 1], gap="small")
        with left:
            chart_card(r.as_of)
            holdings_card(s)
        with right:
            pnl_card(s, r)
            feed_card(s, r)
            accounts_card(r)
    st.segmented_control(  # 手機底部分頁（桌面用 CSS 藏起來）
        "手機分頁",
        MOBILE_TABS,
        default=MOBILE_TABS[0],
        required=True,
        key="m_tab",
        label_visibility="collapsed",
        width="stretch",
    )


live_panel()
