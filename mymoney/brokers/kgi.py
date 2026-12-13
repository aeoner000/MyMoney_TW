"""凱基證券 KGI SUPER PY 介接（只讀）。

依據官方文件 https://superpy.kgieworld.com.tw/kgipythonapi/guide/tw/prefix （2026-12-07 讀取）：
- 安裝 `pip install kgisuperpy`，`import kgisuperpy as kgi`
- 登入 `kgi.login(person_id, person_pwd, simulation)`，登出 `api.logout()`
- 登入後 `api.show_account()` 列出帳號，`api.set_Account(帳號)` 選定後才有 `api.Account`（2026-12-07 正式環境實測）
- 今日成交 `api.Account.ExecReport()`；庫存 `api.Account.Inventory(FType=...)`

文件沒寫清楚、需要用第一筆真實資料確認的地方，集中在 `deal_shares()` 與
`row_to_trade()`，清單見 docs/DESIGN.md「待實測確認」。只讀：不得在此加入下單。
"""

from __future__ import annotations

import importlib
import time
from collections.abc import Callable, Iterable, Mapping
from datetime import date, datetime
from datetime import time as dtime
from decimal import Decimal
from typing import Any

from mymoney.config import KgiSettings
from mymoney.fees import FeeSchedule, estimate_costs
from mymoney.models import Side, Trade

CASH_ORD_CLASS = "0"  # OrdClass 0 = 現股；其他（自營、當沖融資券、現先賣等）不在本系統範圍
_BOARD_LOTS = {"0", "2", "3"}  # OrdLot 0 整股、2 定價、3 鉅額
_ODD_LOTS = {"1", "4"}  # OrdLot 1 盤後零股、4 盤中零股


class UnsupportedTradeError(ValueError):
    """不在本系統範圍的成交（例如融資融券）；略過並提示使用者。"""


def rows_of(result: Any) -> list[Mapping[str, Any]]:
    """ExecReport／Inventory 的回傳型別文件沒寫；範例像表格，這裡同時接受 DataFrame 與 list[dict]。"""
    if result is None:
        return []
    if hasattr(result, "to_dict"):
        return list(result.to_dict("records"))
    return [dict(r) for r in result]


def _s(row: Mapping[str, Any], key: str) -> str:
    v = row.get(key)
    return "" if v is None else str(v).strip()


def deal_shares(deal_qty: str, ord_lot: str) -> int:
    """把 DealQty 換成股數。

    待實測確認：文件沒寫 DealQty 的單位。目前假設整股（OrdLot 0/2/3）是「張」、零股是「股」。
    若對帳發現差 1000 倍，只要改這個函式。
    """
    qty = int(Decimal(deal_qty))
    if ord_lot in _BOARD_LOTS:
        return qty * 1000
    if ord_lot in _ODD_LOTS:
        return qty
    raise UnsupportedTradeError(f"未知的 OrdLot：{ord_lot!r}")


def row_to_trade(row: Mapping[str, Any], fees: FeeSchedule) -> Trade:
    if _s(row, "OrdClass") != CASH_ORD_CLASS:
        raise UnsupportedTradeError(f"{_s(row, 'StockID')} 不是現股成交（OrdClass={_s(row, 'OrdClass')}）")
    side = {"B": Side.BUY, "S": Side.SELL}.get(_s(row, "Side"))
    if side is None:
        raise UnsupportedTradeError(f"未知的買賣別：{_s(row, 'Side')!r}")
    symbol = _s(row, "StockID")
    quantity = deal_shares(_s(row, "DealQty"), _s(row, "OrdLot"))
    price = Decimal(_s(row, "Price"))
    trade_date = _s(row, "TradeDate")
    traded_at = datetime.strptime(trade_date + _s(row, "ReportTime").zfill(6), "%Y%m%d%H%M%S")
    fee, tax = estimate_costs(symbol, side, quantity, price, fees)  # ExecReport 不含手續費與稅
    return Trade(
        broker="kgi",
        # MarketNo 是文件中的「市場成交序號」，和委託書號、日期合起來當成交序號
        trade_id=f"{trade_date}-{_s(row, 'OrderNo')}-{_s(row, 'MarketNo')}",
        symbol=symbol,
        side=side,
        quantity=quantity,
        price=price,
        fee=fee,
        tax=tax,
        traded_at=traded_at,
        fees_estimated=True,
    )


def holdings_from_inventory(rows: Iterable[Mapping[str, Any]]) -> dict[str, int]:
    """Inventory(FType='D') 的明細加總；RQTY 為今日剩餘股數，OTYPE 0 為現股。"""
    out: dict[str, int] = {}
    for r in rows:
        if _s(r, "OTYPE") != CASH_ORD_CLASS:
            continue
        qty = int(Decimal(_s(r, "RQTY") or "0"))
        if qty:
            out[_s(r, "STOCK")] = out.get(_s(r, "STOCK"), 0) + qty
    return out


HISTORY_TIME = dtime(13, 30)  # 對帳單沒有成交時間，一律記在收盤
# 對帳單 Descript → 買賣別。2026-12-07 正式環境實測（近 60 天 46 筆）：當沖每組三筆，
# 「現買當沖」「現賣當沖」是兩邊各自的成交（含各自手續費、稅），「現股當沖」只是損益彙總（金額、手續費為 0），略過。
_STATEMENT_SIDES = {
    "現股買進": Side.BUY,
    "零股買進": Side.BUY,
    "現買當沖": Side.BUY,
    "現股賣出": Side.SELL,
    "零股賣出": Side.SELL,
    "現賣當沖": Side.SELL,
}
_STATEMENT_SUMMARY = {"現股當沖"}


def _dec(row: Mapping[str, Any], key: str) -> Decimal:
    text = _s(row, key).replace(",", "")
    return Decimal(text) if text else Decimal(0)


def statement_trades(rows: Iterable[Mapping[str, Any]], skipped: list[str] | None = None) -> list[Trade]:
    """BalanceStatement(FType="D") 轉成成交（實際手續費、交易稅）。

    實測：QTY 單位是股；買進 NETAMT = −(AMT + FEE)、賣出 = AMT − FEE − TAX；ordClass 0 為現股。
    同一天同一 TERMSEQNO 可能有多筆（當沖），成交序號依出現順序加流水號，重查時順序相同。
    """
    out: list[Trade] = []
    seen: dict[str, int] = {}
    for row in rows:
        day, desc, symbol = _s(row, "TradeDate"), _s(row, "Descript"), _s(row, "Symbol")
        if desc in _STATEMENT_SUMMARY:
            continue
        side = _STATEMENT_SIDES.get(desc)
        if _s(row, "ordClass") != CASH_ORD_CLASS or side is None:
            if skipped is not None:
                skipped.append(f"{day} {symbol}「{desc}」不是現股買賣，未記錄")
            continue
        qty = int(_dec(row, "QTY"))
        if qty <= 0 or not symbol or len(day) != 8:
            if skipped is not None:
                skipped.append(f"{day} {symbol} 對帳單資料不完整，未記錄")
            continue
        base = f"{day}-{_s(row, 'TERMSEQNO')}-{'B' if side is Side.BUY else 'S'}"
        seen[base] = seen.get(base, 0) + 1
        amount = _dec(row, "AMT")
        out.append(
            Trade(
                "kgi",
                f"{base}{seen[base]}",
                symbol,
                side,
                qty,
                amount / qty if amount > 0 else _dec(row, "PRICE"),
                _dec(row, "FEE"),
                _dec(row, "TAX"),
                datetime.combine(datetime.strptime(day, "%Y%m%d").date(), HISTORY_TIME),
            )
        )
    return out


def pick_stock_account(accounts: Iterable[Mapping[str, Any]], wanted: str) -> str:
    """從 show_account() 的清單選證券帳號；實測欄位：account、account_flag（證券）、broker_id。"""
    stock = [str(a.get("account", "")).strip() for a in accounts if str(a.get("account_flag", "")).strip() == "證券"]
    if wanted:
        if wanted in stock:
            return wanted
        raise RuntimeError(f"找不到 KGI_ACCOUNT 指定的證券帳號（共 {len(stock)} 個證券帳號）")
    if len(stock) == 1:
        return stock[0]
    if not stock:
        raise RuntimeError("凱基登入成功，但沒有任何證券帳號")
    raise RuntimeError(f"有 {len(stock)} 個凱基證券帳號，請在 .env 設定 KGI_ACCOUNT 指定一個")


def login_stock_account(sdk: Any, settings: KgiSettings) -> Any:
    """登入並選定證券帳號，回傳有 Account 的 api 物件。"""
    api = sdk.login(settings.person_id, settings.password, settings.simulation)
    if not hasattr(api, "set_Account"):
        # 實測：登入失敗時 kgisuperpy 不拋例外，而是回傳沒有 set_Account 的物件，失敗原因只印在主控台
        raise RuntimeError(
            "凱基登入失敗：請確認帳戶已開通 API 權限、CA 憑證與憑證元件已安裝在這台電腦（見 docs/SETUP.md 5.2）"
        )
    api.set_Account(pick_stock_account(api.show_account() or [], settings.account))
    if not hasattr(api, "Account"):
        raise RuntimeError("凱基選擇證券帳號失敗")
    return api


def _load_sdk() -> Any:
    try:
        return importlib.import_module("kgisuperpy")
    except ImportError as e:
        raise RuntimeError("找不到 kgisuperpy，請先執行 uv add kgisuperpy（見 docs/SETUP.md）") from e


class KgiBroker:
    name = "kgi"

    def __init__(
        self,
        settings: KgiSettings,
        fees: FeeSchedule,
        poll_seconds: int = 15,
        sdk_loader: Callable[[], Any] = _load_sdk,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        if not settings.person_id or not settings.password:
            raise RuntimeError(
                "請在 .env 設定 KGI_PERSON_ID 與 KGI_PASSWORD"
                "（有填 MYMONEY_CREDENTIAL 時，檢查認證管理員裡那筆認證的名稱與內容）"
            )
        self._fees = fees
        self._poll_seconds = poll_seconds
        self._monotonic = monotonic
        self._last_poll: float | None = None
        self.skipped: list[str] = []  # 最近一次查詢略過的成交說明，給畫面顯示
        self._api = login_stock_account(sdk_loader(), settings)

    def fetch_new_trades(self) -> list[Trade]:
        now = self._monotonic()
        if self._last_poll is not None and now - self._last_poll < self._poll_seconds:
            return []
        self._last_poll = now
        trades: list[Trade] = []
        self.skipped = []
        for row in rows_of(self._api.Account.ExecReport()):
            try:
                trades.append(row_to_trade(row, self._fees))
            except UnsupportedTradeError as e:
                self.skipped.append(str(e))
        return trades

    def fetch_history(self, start: date, end: date) -> list[Trade]:
        self.skipped = []
        result = self._api.Account.BalanceStatement(FType="D", StartDate=f"{start:%Y%m%d}", EndDate=f"{end:%Y%m%d}")
        if result is None:  # SDK 參數錯誤時只印訊息、回傳 None
            raise RuntimeError("凱基對帳單查詢沒有回傳資料")
        trades = statement_trades(rows_of(result), self.skipped)
        return [t for t in trades if start <= t.traded_at.date() <= end]

    def fetch_holdings(self) -> dict[str, int] | None:
        return holdings_from_inventory(rows_of(self._api.Account.Inventory(FType="D")))

    def close(self) -> None:
        self._api.logout()
