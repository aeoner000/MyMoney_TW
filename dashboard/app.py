"""Streamlit 儀表板：即時顯示本金價值、剩餘資金、持股、成交紀錄，並可手動補資料。

啟動：uv run streamlit run dashboard/app.py
"""

from __future__ import annotations

from datetime import datetime, time, timedelta
from decimal import Decimal

import pandas as pd
import streamlit as st

from mymoney.config import ConfigError, Settings, load_settings
from mymoney.manual import make_cash_flow, make_manual_trade
from mymoney.models import AUTO_REBATE_PREFIX, OPENING_ID_PREFIX, CashFlowKind, Side, Trade
from mymoney.service import RefreshResult, Tracker
from mymoney.storage import Storage

st.set_page_config(page_title="MyMoney_TW", page_icon="💰", layout="wide")

BROKER_LABELS = {"taishin": "台新", "kgi": "凱基", "mock": "模擬", "other": "其他"}
KIND_LABELS = {
    CashFlowKind.DEPOSIT: "投入本金",
    CashFlowKind.WITHDRAW: "提出本金",
    CashFlowKind.DIVIDEND: "現金股利",
    CashFlowKind.FEE_REBATE: "手續費退佣",
}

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


def money(v: Decimal | None) -> str:
    return "—" if v is None else f"{v:,.0f}"


def broker_label(name: str) -> str:
    return BROKER_LABELS.get(name, name)


# ---------------- 側欄：手動輸入 ----------------
with st.sidebar:
    with st.expander("本金異動／股利／退佣", expanded=not storage.list_cash_flows()):
        with st.form("cash_flow", clear_on_submit=True):
            kind = st.radio("類型", list(KIND_LABELS), format_func=KIND_LABELS.get, horizontal=True)
            amount = st.number_input("金額（元）", min_value=0, step=10_000)
            day = st.date_input("日期", value=datetime.now().date())
            note = st.text_input("備註")
            if st.form_submit_button("記錄"):
                try:
                    storage.add_cash_flow(
                        make_cash_flow(kind, Decimal(int(amount)), datetime.combine(day, time(8, 0)), note)
                    )
                    st.success("已記錄")
                except ValueError as e:
                    st.error(str(e))

    with st.expander("手動新增成交（期初持股、配股、API 未開通時）"):
        with st.form("manual_trade", clear_on_submit=True):
            broker_options = [b for b in settings.brokers if b != "mock"] + ["other"]
            broker = st.selectbox("券商", broker_options, format_func=broker_label)
            symbol = st.text_input("股票代號", placeholder="例：2330")
            side = st.radio(
                "買賣",
                [Side.BUY, Side.SELL],
                format_func=lambda s: "買進" if s is Side.BUY else "賣出",
                horizontal=True,
            )
            c1, c2 = st.columns(2)
            quantity = c1.number_input("股數（1 張 = 1000）", min_value=0, step=1000)
            price = c2.number_input("成交價（配股填 0）", min_value=0.0, step=0.05, format="%.2f")
            c3, c4 = st.columns(2)
            trade_day = c3.date_input("成交日期", value=datetime.now().date())
            trade_time = c4.time_input("時間", value=time(9, 0))
            day_trade = st.checkbox("現股當沖賣出（證交稅減半）")
            own_costs = st.checkbox("自行填寫手續費與交易稅（不勾則依費率估算）")
            c5, c6 = st.columns(2)
            fee_in = c5.number_input("手續費", min_value=0, step=1)
            tax_in = c6.number_input("交易稅", min_value=0, step=1)
            if st.form_submit_button("新增成交"):
                try:
                    trade = make_manual_trade(
                        broker=broker,
                        symbol=symbol,
                        side=side,
                        quantity=int(quantity),
                        price=Decimal(str(price)),
                        traded_at=datetime.combine(trade_day, trade_time),
                        fees=settings.fees_for(broker),
                        day_trade=day_trade,
                        fee=Decimal(int(fee_in)) if own_costs else None,
                        tax=Decimal(int(tax_in)) if own_costs else None,
                    )
                    storage.add_trades([trade], recorded_at=datetime.now())
                    st.success(f"已新增：{trade.symbol} {quantity:,} 股，手續費 {trade.fee}、交易稅 {trade.tax}")
                except ValueError as e:
                    st.error(str(e))

    choices = {"每小時": 3600, "每 30 分鐘": 1800, "每 10 分鐘": 600, "只在按「立即更新」時": None}
    default = next((i for i, v in enumerate(choices.values()) if v == settings.sync_seconds), 0)
    picked = st.selectbox("自動向券商、報價查詢", list(choices), index=default)
    interval = choices[picked]
    # 沒到查詢時間時，畫面上的其他操作只用資料庫重算，不會查券商；「只在按下時」等於永遠不自動到期
    tracker.sync_seconds = interval or 10**9
    sources = "、".join(broker_label(s.name) for s in tracker.sources) or "無（只用手動輸入）"
    st.caption(f"成交來源：{sources}\n\n報價來源：{tracker.quote_source.name}\n\n只讀查詢，本系統不會下單。")


# ---------------- 主畫面 ----------------
def show_alerts(r: RefreshResult) -> None:
    if r.ledger_error:
        st.error(f"帳本計算失敗：{r.ledger_error}")
    for w in r.warnings:
        st.warning(w)
    if r.holdings_diffs:
        st.warning("帳本持股和券商庫存不一致，請到「對帳」分頁查看。")
    s = r.snapshot
    if s is not None:
        if not storage.list_cash_flows():
            st.info("還沒有輸入本金：請先在左側「本金異動」輸入投入的本金。")
        elif s.cash < 0:
            st.warning("剩餘資金是負數：投入本金可能少記了，或有成交重複輸入。")
        if s.missing_quotes:
            st.warning(f"取不到報價，暫以成本計算市值：{'、'.join(s.missing_quotes)}")


def show_metrics(r: RefreshResult) -> None:
    s = r.snapshot
    pct = s.total_return_pct
    c = st.columns(4)
    c[0].metric(
        "目前本金價值",
        money(s.total_equity),
        delta=None if pct is None else f"{money(s.total_return)}（{pct:.2f}%）",
        help="實際本金 = 剩餘資金 + 持股市值 + 待退手續費折讓",
    )
    c[1].metric("投入本金", money(s.net_deposit))
    c[2].metric("剩餘資金", money(s.cash), help="現在交割戶能動用的錢；台新手續費照全額扣，折讓退回後才加回")
    c[3].metric("持股市值", money(s.market_value))
    c = st.columns(5)
    c[0].metric("未實現損益", money(s.unrealized_pnl))
    c[1].metric("已實現損益", money(s.realized_pnl))
    c[2].metric("現金股利", money(s.dividend_income))
    c[3].metric("待退手續費折讓", money(s.rebate_receivable), help="已算進本金價值；退回日才加進剩餘資金")
    invested = s.market_value / s.total_equity * 100 if s.total_equity > 0 else Decimal(0)
    c[4].metric("持股比例", f"{invested:.1f}%")
    show_rebates(r)


def show_rebates(r: RefreshResult) -> None:
    """月退制券商：成交時記全額手續費，隔月退回日自動把折讓加回剩餘資金；這裡顯示還沒退回的部分。"""
    if r.pending_rebates:
        st.caption(
            "待退手續費折讓（已算進本金價值，退回日才加進剩餘資金）　"
            + "；".join(
                f"{broker_label(p.broker)} {p.month}：手續費 {money(p.fee_total)} × {p.rate} = "
                f"{money(p.amount)}，{p.pay_at:%m/%d} 退回"
                for p in r.pending_rebates
            )
        )


def tab_positions(s) -> None:
    if not s.positions:
        st.write("目前沒有持股。")
        return
    rows = []
    for p in s.positions:
        rows.append(
            {
                "股票": p.symbol,
                "名稱": p.name,
                "股數": p.quantity,
                "平均成本": float(p.avg_cost.quantize(Decimal("0.01"))),
                "現價": None if p.market_price is None else float(p.market_price),
                "市值": None if p.market_value is None else float(p.market_value),
                "未實現損益": None if p.unrealized_pnl is None else float(p.unrealized_pnl),
                "報酬率%": None
                if p.unrealized_pnl is None or p.cost_basis == 0
                else round(float(p.unrealized_pnl / p.cost_basis * 100), 2),
                "占本金%": round(float((p.market_value or p.cost_basis) / s.total_equity * 100), 1)
                if s.total_equity > 0
                else None,
            }
        )
    st.dataframe(pd.DataFrame(rows), hide_index=True, width="stretch")


def tab_history() -> None:
    span = st.radio("範圍", ["今天", "近 30 天", "全部"], horizontal=True, key="hist_span")
    since = {
        "今天": datetime.combine(datetime.now().date(), time.min),
        "近 30 天": datetime.now() - timedelta(days=30),
        "全部": None,
    }[span]
    hist = storage.equity_history(since)
    if not hist:
        st.write("還沒有歷史紀錄。")
        return
    df = pd.DataFrame(
        [(t, float(d), float(e), float(c)) for t, d, c, _, e in hist],
        columns=["時間", "投入本金", "本金價值", "剩餘資金"],
    ).set_index("時間")
    st.line_chart(df)


def trade_source(t: Trade) -> str:
    if t.is_opening:
        return "期初持股"
    return "手動" if t.is_manual else "API"


def trade_label(t: Trade) -> str:
    return (
        f"{t.traded_at:%Y-%m-%d %H:%M} {broker_label(t.broker)} {t.symbol} "
        f"{'買' if t.side is Side.BUY else '賣'} {t.quantity:,} 股 @ {t.price}"
    )


def tab_trades() -> None:
    trades = list(reversed(storage.list_trades()))
    if not trades:
        st.write("還沒有成交紀錄。")
        return
    st.dataframe(
        pd.DataFrame(
            [
                {
                    "時間": t.traded_at,
                    "券商": broker_label(t.broker),
                    "股票": t.symbol,
                    "買賣": "買" if t.side is Side.BUY else "賣",
                    "股數": t.quantity,
                    "價格": float(t.price),
                    "手續費": float(t.fee),
                    "交易稅": float(t.tax),
                    "現金變動": float(t.cash_change),
                    "費用": "估算" if t.fees_estimated else "實際",
                    "來源": trade_source(t),
                }
                for t in trades
            ]
        ),
        hide_index=True,
        width="stretch",
    )
    manual = [t for t in trades if t.is_manual]
    if manual:
        with st.expander("刪除手動輸入的成交"):
            pick = st.selectbox("選擇成交", manual, key="del_trade", format_func=trade_label)
            if st.button("刪除這筆成交", key="del_trade_btn"):
                storage.delete_manual_trade(pick.broker, pick.trade_id)
                st.rerun()
    openings = [t for t in trades if t.is_opening]
    if openings:
        with st.expander("刪除期初持股（連同對應的投入本金一起刪，可再從「對帳」重新匯入）"):
            pick = st.selectbox("選擇期初持股", openings, key="del_opening", format_func=trade_label)
            if st.button("刪除這筆期初持股", key="del_opening_btn"):
                storage.delete_opening(pick.broker, pick.trade_id)
                st.rerun()


def tab_cash_flows() -> None:
    flows = list(reversed(storage.list_cash_flows()))
    if not flows:
        st.write("還沒有本金異動。")
        return
    st.dataframe(
        pd.DataFrame(
            [
                {"日期": f.occurred_at.date(), "類型": KIND_LABELS[f.kind], "金額": float(f.amount), "備註": f.note}
                for f in flows
            ]
        ),
        hide_index=True,
        width="stretch",
    )
    deletable = [f for f in flows if not f.flow_id.startswith((AUTO_REBATE_PREFIX, OPENING_ID_PREFIX))]
    if not deletable:
        return
    with st.expander("刪除本金異動（自動折讓依成交重算；期初持股的本金請到「成交紀錄」連同持股一起刪）"):
        pick = st.selectbox(
            "選擇紀錄",
            deletable,
            key="del_flow",
            format_func=lambda f: f"{f.occurred_at:%Y-%m-%d} {KIND_LABELS[f.kind]} {money(f.amount)} {f.note}",
        )
        if st.button("刪除這筆紀錄", key="del_flow_btn"):
            storage.delete_cash_flow(pick.flow_id)
            st.rerun()


def tab_reconcile(r: RefreshResult) -> None:
    if r.holdings_checked_at is None:
        st.write("目前的券商來源不提供庫存查詢（台新模擬環境、手動輸入都不能對帳）。")
        return
    st.caption(f"上次對帳：{r.holdings_checked_at:%H:%M:%S}")
    if not r.holdings_diffs:
        st.success("帳本持股與券商庫存一致。")
        return
    st.dataframe(
        pd.DataFrame(
            [
                {
                    "券商": broker_label(d.broker),
                    "股票": d.symbol,
                    "帳本股數": d.ledger_qty,
                    "券商庫存股數": d.broker_qty,
                    "差額": d.broker_qty - d.ledger_qty,
                }
                for d in r.holdings_diffs
            ]
        ),
        hide_index=True,
        width="stretch",
    )
    st.caption(
        "常見原因：開始記帳前的持股還沒匯入（用下方按鈕）、配股未輸入、"
        "或券商欄位單位與假設不同（差 1000 倍時請看 docs/DESIGN.md「待實測確認」）。"
    )
    show_opening_import()


def show_opening_import() -> None:
    plans = tracker.opening_plans()
    if not plans:
        return
    st.subheader("從券商庫存匯入期初持股")
    st.caption(
        "把券商庫存比帳本多的股數，以券商的成本（含買進手續費）記成期初持股，"
        f"時間記在帳本最早一筆紀錄（{tracker.opening_time():%Y-%m-%d %H:%M}）。"
        "每檔會同時記一筆等額的「投入本金」，所以剩餘資金不變、投入本金增加持股成本。"
        "期初持股的手續費不算進月退折讓。"
    )
    st.dataframe(
        pd.DataFrame(
            [
                {
                    "券商": broker_label(p.broker),
                    "股票": p.symbol,
                    "名稱": p.name,
                    "補入股數": p.quantity,
                    "平均成交價": float(p.avg_price),
                    "總成本（含手續費）": float(p.cost),
                }
                for p in plans
            ]
        ),
        hide_index=True,
        width="stretch",
    )
    total = sum((p.cost for p in plans), Decimal(0))
    if st.button(f"匯入 {len(plans)} 檔期初持股（投入本金增加 {money(total)}）", key="import_opening", type="primary"):
        added = tracker.import_opening(plans)
        st.success(f"已匯入 {len(added)} 檔期初持股。")
        st.rerun()


@st.fragment(run_every=interval)
def live_panel() -> None:
    force = st.button("立即更新（查券商成交、庫存與報價）", key="sync_now")
    r = tracker.refresh(force=force)
    synced = f"{r.last_sync_at:%Y-%m-%d %H:%M:%S}" if r.last_sync_at else "尚未查詢"
    st.caption(
        f"計算時間 {r.as_of:%H:%M:%S}　上次向券商與報價查詢 {synced}"
        + (f"（本次新增成交 {len(r.new_trades)} 筆）" if r.synced else "")
        + (f"　沿用上次報價：{'、'.join(r.stale_quotes)}" if r.stale_quotes else "")
    )
    for f in r.finalized:
        st.info(
            f"{broker_label(f.broker)}：已用對帳單補齊 {f.start:%m/%d}～{f.end:%m/%d} 的成交 {f.trades} 筆"
            "（實際手續費與稅）"
        )
    show_alerts(r)
    if r.snapshot is not None:
        show_metrics(r)
    tabs = st.tabs(["持股", "本金走勢", "成交紀錄", "本金異動", "對帳"])
    with tabs[0]:
        if r.snapshot is not None:
            tab_positions(r.snapshot)
    with tabs[1]:
        tab_history()
    with tabs[2]:
        tab_trades()
    with tabs[3]:
        tab_cash_flows()
    with tabs[4]:
        tab_reconcile(r)


st.title("MyMoney_TW 我的錢")
live_panel()
