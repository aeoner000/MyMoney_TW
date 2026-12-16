"""台新證券新一代 SDK（`taishin_sdk`）介接（只讀）。

依據：
- 官方文件 https://ml-fugle-api.tssco.com.tw/FugleSDK/docs/trading/quickstart （2026-12-07 讀取）
- 實際安裝的 taishin_sdk 1.0.2 函式簽名（2026-12-07 檢查）：
  `TaishinSDK().login(personal_id, pass, cert_path, cert_pass=None)` 回傳帳號清單；
  `sdk.stock.get_filled_detail(account, symbol=None)` 今日成交明細；
  `sdk.accounting.inventories(account)` 庫存。
- 即時報價（2026-12-16 正式環境實測）：`sdk.init_realtime(account)` 取得富果行情權限後，
  `sdk.marketdata.rest_client.options` 有 `base_url`（含 `/v1.0`）與 `bearer_token`；
  查 `{base_url}/stock/intraday/quote/{代號}`，欄位 `bids[0].price` 最佳買價、`lastPrice` 最後成交價、
  `previousClose` 昨收、`lastUpdated`（微秒）。不用 SDK 的 `rest_client.stock`：它和新版
  `fugle_marketdata` 不相容（網址重複版本號會直接報錯），而且查詢沒有等待上限。

本系統只呼叫上面這些查詢；SDK 裡的下單、改單函式一律不得使用。
新版 SDK 沒有模擬環境，登入的就是正式帳號（只查詢，不影響帳戶）。

今日成交明細沒有逐筆成交序號，所以依「交易日＋委託書號」加總成交股數與金額，
和已記錄的部分相減，差額才是新成交；成交序號 = 日期-委託書號-累計股數。
不論 SDK 回傳的是逐筆成交或委託彙總，這個做法都不會重複記帳。
欄位轉換集中在 `fill_row()`、`holdings_from_inventories()`，待實測確認的項目見 docs/DESIGN.md。
"""

from __future__ import annotations

import importlib
import json
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import date, datetime
from datetime import time as dtime
from decimal import Decimal, InvalidOperation
from typing import Any

from mymoney.config import TaishinSettings
from mymoney.fees import FeeSchedule, estimate_costs
from mymoney.models import BrokerPosition, Quote, Side, Trade

QUOTE_TIMEOUT = 10  # 秒：單檔即時報價最多等多久

CASH_ORDER_TYPES = {"0", "Stock", "stock", "OrderType.Stock"}  # 現股；融資券、現賣不在範圍


class TaishinApiError(RuntimeError):
    pass


def unwrap(result: Any) -> Any:
    """SDK 查詢可能直接回傳資料，或包成 {is_success, data, message}；兩種都接受。"""
    if result is not None and hasattr(result, "is_success"):
        if not result.is_success:
            raise TaishinApiError(str(getattr(result, "message", "") or "台新 API 回傳失敗"))
        return getattr(result, "data", None)
    return result


def as_list(data: Any) -> list[Any]:
    if data is None:
        return []
    if isinstance(data, list | tuple):
        return list(data)
    return [data]


def _get(obj: Any, *names: str) -> Any:
    for n in names:
        v = obj.get(n) if isinstance(obj, dict) else getattr(obj, n, None)
        if v is not None and v != "":
            return v
    return None


def _text(v: Any) -> str:
    v = getattr(v, "name", v)  # 列舉取名稱，例如 BSAction.Buy → "Buy"
    return "" if v is None else str(v).strip()


def parse_side(v: Any) -> Side | None:
    t = _text(v).lower().rsplit(".", 1)[-1]
    if t in {"buy", "b"}:
        return Side.BUY
    if t in {"sell", "s"}:
        return Side.SELL
    return None


@dataclass(frozen=True, slots=True)
class FillRow:
    day: str  # YYYYMMDD
    order_no: str
    symbol: str
    side: Side
    quantity: int  # 股
    price: Decimal


def fill_row(obj: Any, today: str) -> FillRow | None:
    """把一筆今日成交明細轉成 FillRow；不是可辨識的現股買賣時回傳 None。"""
    side = parse_side(_get(obj, "buy_sell"))
    order_no = _text(_get(obj, "order_no"))
    symbol = _text(_get(obj, "symbol", "stock_no"))
    qty = _get(obj, "filled_qty", "filled_quantity")
    price = _get(obj, "filled_price", "filled_avg_price")
    if side is None or not order_no or not symbol or qty is None or price is None:
        return None
    quantity = int(Decimal(str(qty)))  # 官方文件：filled_qty 單位為「股」
    if quantity <= 0:
        return None
    day = _text(_get(obj, "filled_date")).replace("/", "").replace("-", "") or today
    return FillRow(day, order_no, symbol, side, quantity, Decimal(str(price)))


class OrderFillTracker:
    """依（交易日, 委託書號）累計股數與金額，只回報新增的部分。"""

    def __init__(self, fees: FeeSchedule) -> None:
        self._fees = fees
        self._seen: dict[tuple[str, str], tuple[int, Decimal]] = {}

    def seed(self, known: Iterable[Trade]) -> None:
        for t in known:
            if t.broker != "taishin" or t.is_manual:
                continue
            day, rest = t.trade_id.split("-", 1)
            order_no = rest.rsplit("-", 1)[0]
            qty, amount = self._seen.get((day, order_no), (0, Decimal(0)))
            self._seen[(day, order_no)] = (qty + t.quantity, amount + t.gross_amount)

    def new_trades(self, rows: Iterable[FillRow], received_at: datetime) -> list[Trade]:
        totals: dict[tuple[str, str], tuple[FillRow, int, Decimal]] = {}
        for r in rows:
            key = (r.day, r.order_no)
            first, qty, amount = totals.get(key, (r, 0, Decimal(0)))
            totals[key] = (first, qty + r.quantity, amount + r.price * r.quantity)

        out: list[Trade] = []
        for key, (row, qty, amount) in sorted(totals.items()):
            prev_qty, prev_amount = self._seen.get(key, (0, Decimal(0)))
            if qty <= prev_qty:
                continue
            new_qty = qty - prev_qty
            price = ((amount - prev_amount) / new_qty).quantize(Decimal("0.0001")).normalize()
            fee, tax = estimate_costs(row.symbol, row.side, new_qty, price, self._fees)
            traded_at = (
                received_at
                if key[0] == received_at.strftime("%Y%m%d")
                else (datetime.strptime(key[0] + "133000", "%Y%m%d%H%M%S"))
            )
            out.append(
                Trade(
                    broker="taishin",
                    trade_id=f"{key[0]}-{key[1]}-{qty}",
                    symbol=row.symbol,
                    side=row.side,
                    quantity=new_qty,
                    price=price,
                    fee=fee,
                    tax=tax,
                    traded_at=traded_at,  # 明細沒有逐筆時間，用發現這筆成交的時間
                    fees_estimated=True,
                )
            )
            self._seen[key] = (qty, amount)
        return out


def _dec(value: Any) -> Decimal:
    text = _text(value).replace(",", "")
    return Decimal(text) if text else Decimal(0)


def positions_from_inventories(data: Any) -> list[BrokerPosition]:
    """inventories 回傳的 position_summaries 轉成現股庫存，同一檔加總。

    2026-12-07 正式環境實測：current_quantity 單位是股；cost = amount（成交金額）+ fee（買進手續費）；
    average_filled_price 為平均成交價；order_type "0" 為現股。
    """
    merged: dict[str, BrokerPosition] = {}
    for resp in as_list(data):
        summaries = _get(resp, "position_summaries")
        for p in as_list(summaries if summaries is not None else resp):
            order_type = _text(_get(p, "order_type"))
            if order_type and order_type not in CASH_ORDER_TYPES:
                continue
            symbol = _text(_get(p, "symbol"))
            qty = int(_dec(_get(p, "current_quantity", "today_quantity")))
            if not symbol or qty <= 0:
                continue
            cost = _dec(_get(p, "cost"))
            avg = _dec(_get(p, "average_filled_price", "average_price"))
            old = merged.get(symbol)
            if old is not None:
                qty, cost = qty + old.quantity, cost + old.cost
                avg = (avg * (qty - old.quantity) + old.avg_price * old.quantity) / qty
            merged[symbol] = BrokerPosition(symbol, qty, cost, avg, _text(_get(p, "symbol_name", "name")))
    return [merged[s] for s in sorted(merged)]


HISTORY_TIME = dtime(13, 30)  # 對帳單沒有成交時間，一律記在收盤；同一時間先算買進再算賣出


def statement_trades(data: Any, skipped: list[str] | None = None) -> list[Trade]:
    """accounting.account_statment 的 filled_records 轉成成交（實際手續費、交易稅）。

    2026-12-07 正式環境實測（近 60 天 70 筆）：filled_qty 單位是股；net_amount 買進 = −(filled_amount + fee)、
    賣出 = filled_amount − fee − tax；(filled_date, order_no, filled_no) 不重複；order_type "0" 為現股。
    價格用 filled_amount ÷ 股數，讓價金剛好等於券商的成交金額。
    """
    out: list[Trade] = []
    for resp in as_list(data):
        records = _get(resp, "filled_records")
        for r in as_list(records if records is not None else resp):
            day = _text(_get(r, "filled_date"))
            order_no, filled_no = _text(_get(r, "order_no")), _text(_get(r, "filled_no"))
            symbol, side = _text(_get(r, "symbol")), parse_side(_get(r, "buy_sell"))
            order_type = _text(_get(r, "order_type"))
            if order_type and order_type not in CASH_ORDER_TYPES:
                if skipped is not None:
                    kind = _text(_get(r, "order_type_name")) or order_type
                    skipped.append(f"{day} {symbol} 非現股（{kind}），未記錄")
                continue
            qty = int(_dec(_get(r, "filled_qty")))
            if side is None or qty <= 0 or not symbol or len(day) != 8:
                if skipped is not None:
                    skipped.append(f"{day} {symbol} 對帳單資料不完整，未記錄")
                continue
            amount = _dec(_get(r, "filled_amount"))
            price = amount / qty if amount > 0 else _dec(_get(r, "filled_price"))
            out.append(
                Trade(
                    "taishin",
                    f"{day}-{order_no}-F{filled_no}",
                    symbol,
                    side,
                    qty,
                    price,
                    _dec(_get(r, "fee")),
                    _dec(_get(r, "tax")),
                    datetime.combine(datetime.strptime(day, "%Y%m%d").date(), HISTORY_TIME),
                )
            )
    return out


def holdings_from_inventories(data: Any) -> dict[str, int]:
    """現股股數 {股票代號: 股數}。"""
    return {p.symbol: p.quantity for p in positions_from_inventories(data)}


def pick_account(accounts: list[Any], wanted: str) -> Any:
    if not accounts:
        raise TaishinApiError("登入成功但沒有任何帳號")
    if wanted:
        for a in accounts:
            if _text(_get(a, "account")) == wanted:
                return a
        raise TaishinApiError(f"找不到 TAISHIN_ACCOUNT 指定的帳號（共 {len(accounts)} 個帳號）")
    stock_accounts = [a for a in accounts if _text(_get(a, "account_type")) in {"", "stk"}]
    if len(stock_accounts) == 1:
        return stock_accounts[0]
    raise TaishinApiError(f"有 {len(stock_accounts)} 個證券帳號，請在 .env 設定 TAISHIN_ACCOUNT 指定一個")


def _positive(v: Any) -> Decimal | None:
    try:
        p = Decimal(str(v))
    except (InvalidOperation, ValueError):
        return None
    return p if p.is_finite() and p > 0 else None


def quote_from_realtime(data: Any, now: datetime) -> Quote | None:
    """富果即時報價 → Quote。價格依序：最佳買價 → 最後成交價 → 昨收（市值用賣得掉的價格估）。"""
    if not isinstance(data, dict):
        return None
    symbol = _text(data.get("symbol"))
    bids = data.get("bids") or []
    best_bid = bids[0].get("price") if bids and isinstance(bids[0], dict) else None
    price = next(
        (p for v in (best_bid, data.get("lastPrice"), data.get("previousClose")) if (p := _positive(v))),
        None,
    )
    if not symbol or price is None:
        return None
    quoted_at = now
    updated = data.get("lastUpdated")
    if isinstance(updated, int | float) and updated > 0:
        try:
            quoted_at = min(datetime.fromtimestamp(updated / 1_000_000), now)  # 微秒；不晚於本機時間
        except (OverflowError, OSError, ValueError):
            quoted_at = now
    return Quote(symbol, price, quoted_at, _text(data.get("name")))


def realtime_endpoint(sdk: Any, account: Any) -> tuple[str, str]:
    """取得富果行情的網址與權杖（init_realtime 之後才有）。"""
    sdk.init_realtime(account)
    options = getattr(getattr(getattr(sdk, "marketdata", None), "rest_client", None), "options", None) or {}
    base, token = str(options.get("base_url") or ""), str(options.get("bearer_token") or "")
    if not base.startswith("https://") or not token:
        raise TaishinApiError("台新行情權限取得失敗（init_realtime 沒有回傳網址或權杖）")
    return base.rstrip("/"), token


def _http_json(url: str, token: str, timeout: float = QUOTE_TIMEOUT) -> Any:
    # 網址由 SDK 提供且已檢查是 https；權杖只放在標頭，不寫進錯誤訊息
    req = urllib.request.Request(url, headers={"Authorization": f"Bearer {token}"})  # noqa: S310
    with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310
        return json.loads(resp.read().decode("utf-8"))


def _load_sdk() -> Any:
    try:
        return importlib.import_module("taishin_sdk")
    except ImportError as e:
        raise RuntimeError("找不到 taishin_sdk，請依 docs/SETUP.md 安裝台新提供的 wheel") from e


class TaishinBroker:
    name = "taishin"

    def __init__(
        self,
        settings: TaishinSettings,
        fees: FeeSchedule,
        known_trades: Iterable[Trade] = (),
        poll_seconds: int = 15,
        sdk_loader: Callable[[], Any] = _load_sdk,
        clock: Callable[[], datetime] = datetime.now,
        monotonic: Callable[[], float] = time.monotonic,
        http_json: Callable[[str, str], Any] = _http_json,
    ) -> None:
        self._http_json = http_json
        self._realtime: tuple[str, str] | None = None  # 行情網址與權杖；第一次查報價時才取得
        missing = [
            n
            for n, v in (
                ("TAISHIN_PERSONAL_ID", settings.personal_id),
                ("TAISHIN_PASSWORD", settings.password),
                ("TAISHIN_CERT_PATH", settings.cert_path),
            )
            if not v
        ]
        if missing:
            raise RuntimeError(
                "請在 .env 設定 "
                + "、".join(missing)
                + "（有填 MYMONEY_CREDENTIAL 時，檢查認證管理員裡那筆認證的名稱與內容）"
            )
        self._clock = clock
        self._monotonic = monotonic
        self._poll_seconds = poll_seconds
        self._last_poll: float | None = None
        self._tracker = OrderFillTracker(fees)
        self._tracker.seed(known_trades)
        self.sdk = sdk_loader().TaishinSDK()
        accounts = as_list(
            unwrap(
                self.sdk.login(
                    settings.personal_id, settings.password, settings.cert_path, settings.cert_password or None
                )
            )
        )
        self.account = pick_account(accounts, settings.account)
        self.skipped: list[str] = []

    def fetch_new_trades(self) -> list[Trade]:
        now_mono = self._monotonic()
        if self._last_poll is not None and now_mono - self._last_poll < self._poll_seconds:
            return []
        self._last_poll = now_mono
        now = self._clock()
        rows: list[FillRow] = []
        self.skipped = []
        for obj in as_list(unwrap(self.sdk.stock.get_filled_detail(self.account))):
            row = fill_row(obj, now.strftime("%Y%m%d"))
            if row is None:
                self.skipped.append(f"無法辨識的成交資料（委託書號 {_text(_get(obj, 'order_no')) or '?'}）")
            else:
                rows.append(row)
        return self._tracker.new_trades(rows, now)

    def fetch_history(self, start: date, end: date) -> list[Trade]:
        self.skipped = []
        data = unwrap(self.sdk.accounting.account_statment(self.account, f"{start:%Y%m%d}", f"{end:%Y%m%d}"))
        return [t for t in statement_trades(data, self.skipped) if start <= t.traded_at.date() <= end]

    def fetch_positions(self) -> list[BrokerPosition] | None:
        return positions_from_inventories(unwrap(self.sdk.accounting.inventories(self.account)))

    def fetch_holdings(self) -> dict[str, int] | None:
        return holdings_from_inventories(unwrap(self.sdk.accounting.inventories(self.account)))

    def fetch_quotes(self, symbols: Iterable[str]) -> dict[str, Quote]:
        """即時報價（只查，不訂閱）；查無此檔的不放進結果，其他錯誤拋出例外。"""
        out: dict[str, Quote] = {}
        for symbol in sorted({s.strip() for s in symbols if s.strip()}):
            quote = quote_from_realtime(self._quote_json(symbol), self._clock())
            if quote is not None:
                out[symbol] = quote
        return out

    def _quote_json(self, symbol: str) -> Any:
        for attempt in range(2):
            if self._realtime is None:
                self._realtime = realtime_endpoint(self.sdk, self.account)
            base, token = self._realtime
            try:
                return self._http_json(f"{base}/stock/intraday/quote/{urllib.parse.quote(symbol)}", token)
            except urllib.error.HTTPError as e:
                if e.code == 404:
                    return None
                if e.code in (401, 403) and attempt == 0:
                    self._realtime = None  # 權杖過期：重新取得一次再查
                    continue
                raise TaishinApiError(f"台新報價查詢失敗（HTTP {e.code}）") from None
        return None
