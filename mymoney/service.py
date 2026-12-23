"""同步流程：向各券商取成交寫入資料庫 → 取報價 → 算本金價值 → 記錄歷史 → 與券商庫存對帳。

每次 refresh() 都可以重複呼叫：成交依（券商, 成交序號）去重，不會重複記帳。
畫面用 start_sync()（背景同步）加 view()（只用資料庫與上次報價），查券商時畫面不用等。
單一來源出錯只會變成警告，不會讓整個畫面停掉。
"""

from __future__ import annotations

import threading
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from decimal import ROUND_DOWN, Decimal

from mymoney.brokers import (
    Closeable,
    HistorySource,
    HoldingsSource,
    PositionSource,
    TradeSource,
    create_trade_source,
)
from mymoney.config import Settings
from mymoney.fees import DEFAULT_FEES, FeeSchedule
from mymoney.ledger import (
    MARKET_CLOSE,
    DailyRow,
    LedgerError,
    MonthGain,
    MonthlyRebate,
    YearGain,
    build_snapshot,
    close_gap_days,
    close_on,
    history_points,
    holdings_by_symbol,
    merge_history,
    monthly_gains,
    monthly_rebates,
    prestart_gain_amount,
    rebate_receivable_at,
    yearly_gains,
)
from mymoney.models import (
    AUTO_REBATE_PREFIX,
    OPENING_ID_PREFIX,
    PRESTART_GAIN_ID,
    BrokerPosition,
    CashFlow,
    CashFlowKind,
    HistoryEvent,
    PortfolioSnapshot,
    Quote,
    Side,
    Trade,
)
from mymoney.quotes import QuoteSource, create_quote_source
from mymoney.quotes.history import CloseSource, TwHistoryCloses
from mymoney.storage import SOURCE_CLOSE_EST, Storage


@dataclass(frozen=True, slots=True)
class HoldingsDiff:
    broker: str
    symbol: str
    ledger_qty: int  # 帳本算出的股數
    broker_qty: int  # 券商庫存股數


@dataclass(frozen=True, slots=True)
class OpeningPlan:
    """要從券商庫存補進帳本的期初持股：券商庫存比帳本多出的股數，成本依券商均價按比例計算。"""

    broker: str
    symbol: str
    name: str
    quantity: int
    cost: Decimal  # 含買進手續費
    avg_price: Decimal

    def to_trade(self, trade_id: str, at: datetime) -> Trade:
        price = self.avg_price
        fee = self.cost - price * self.quantity  # 讓總成本剛好等於券商成本
        if price <= 0 or fee < 0:  # 均價缺漏或捨入誤差：改用總成本換算均價
            price = (self.cost / self.quantity).quantize(Decimal("0.0001"), rounding=ROUND_DOWN)
            fee = self.cost - price * self.quantity
        return Trade(self.broker, trade_id, self.symbol, Side.BUY, self.quantity, price, fee, Decimal(0), at)


@dataclass(slots=True)
class RefreshResult:
    as_of: datetime
    snapshot: PortfolioSnapshot | None
    new_trades: list[Trade] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    ledger_error: str | None = None
    stale_quotes: tuple[str, ...] = ()  # 這次沒更新到、沿用上次報價的股票
    holdings_diffs: list[HoldingsDiff] = field(default_factory=list)
    holdings_checked_at: datetime | None = None
    pending_rebates: list[MonthlyRebate] = field(default_factory=list)  # 月退制：還沒到退回日的退佣
    synced: bool = False  # 這次有沒有向券商與報價來源查詢（沒到查詢時間時只用資料庫重算）
    last_sync_at: datetime | None = None
    finalized: list[FinalizedRange] = field(default_factory=list)  # 這次用對帳單定稿的日期範圍
    opening_imported: list[Trade] = field(default_factory=list)  # 這次自動匯入的期初持股
    closes_filled: list[date] = field(default_factory=list)  # 這次用歷史收盤價補上收盤總價值的日子


@dataclass(frozen=True, slots=True)
class FinalizedRange:
    broker: str
    start: date
    end: date
    trades: int  # 寫入的成交筆數


@dataclass(frozen=True, slots=True)
class HistoryImportPlan:
    """匯入記帳前歷年明細的預覽：寫入前先給使用者確認。"""

    events: list[HistoryEvent]
    net_deposit: Decimal  # 歷年本金淨投入（投入 − 提出）
    income: Decimal  # 歷年已實現損益與其他收支合計
    start: datetime | None  # 開始記帳的時間（期初本金的時間）
    opening_deposit: Decimal  # 開始記帳那一刻記的本金（期初餘額 + 期初持股成本）
    prestart_gain: Decimal  # 記帳前累計損益 = opening_deposit − net_deposit
    late_events: int  # 日期在開始記帳當天或之後、不會用到的明細筆數

    @property
    def cost_value(self) -> Decimal:
        """記帳前最後一天的成本口徑總價值。"""
        return self.net_deposit + self.income


MARKET_OPEN = time(9, 0)
MAX_HISTORY_DAYS = 90  # 一次最多補幾天（券商對帳單查詢區間有限）
CALENDAR_SYMBOL = "0050"  # 判斷哪天有開市的參考股票：每個交易日都有成交


class Tracker:
    def __init__(
        self,
        storage: Storage,
        sources: Sequence[TradeSource],
        quote_source: QuoteSource,
        snapshot_seconds: int = 60,
        clock: Callable[[], datetime] = datetime.now,
        startup_warnings: Sequence[str] = (),
        fees_for: Callable[[str], FeeSchedule] = lambda _broker: DEFAULT_FEES,
        sync_seconds: int = 0,
        auto_opening: bool = False,
        close_source: CloseSource | None = None,
        connect: Callable[[], tuple[list[TradeSource], list[str]]] | None = None,
        login: Callable[[str], TradeSource] | None = None,
        relogin_after: timedelta | None = None,
        relogin_on_error: bool = False,
    ) -> None:
        self.storage = storage
        self._connect = connect  # 延後到第一次同步才登入券商；回傳（來源, 警告）
        # 重新登入一家券商：回傳新的來源。None = 不重新登入（測試、沒有券商時）
        self._login = login
        self.relogin_after = relogin_after  # 登入超過這段時間，下次同步前重新登入；None = 不定時
        self.relogin_on_error = relogin_on_error  # 查詢失敗時重新登入那家券商並重查一次
        self._logged_in_at: dict[str, datetime] = {}  # 成功登入過的券商與登入時間；只重新登入這些
        self._failed: set[str] = set()  # 這次同步查詢失敗的券商
        self.close_source = close_source  # 歷史收盤價：補沒開程式那幾天的收盤總價值；None = 不補
        self.sync_seconds = sync_seconds  # 自動查詢間隔；0 = 每次 refresh 都查（測試、命令列用）
        # True：券商第一次查到庫存、帳本還沒有這家的期初持股時，自動匯入（之後的差異只提示，不自動補）
        self.auto_opening = auto_opening
        self._fresh_positions: set[str] = set()  # 這次同步成功查到庫存成本的券商
        self.sources = list(sources)
        self.quote_source = quote_source
        self._snapshot_every = timedelta(seconds=snapshot_seconds)
        self._clock = clock
        self.startup_warnings = list(startup_warnings)
        self._fees_for = fees_for
        self._quotes: dict[str, Quote] = {}
        self._names_tried: dict[str, date] = {}  # 補查過股名的代號與日期：查不到的一天最多查一次
        self._last_saved = storage.latest_snapshot_time()
        self._broker_qty: dict[str, dict[str, int]] = {}  # 最近一次查到的券商庫存股數
        self._holdings_checked_at: datetime | None = None
        self._positions: dict[str, list[BrokerPosition]] = {}  # 最近一次對帳查到的券商庫存（含成本）
        self._last_sync: datetime | None = None
        self._last_attempt: datetime | None = None  # 最近一次嘗試同步（含失敗），失敗後不會馬上一直重試
        self._last_result: RefreshResult | None = None  # 最近一次同步的結果，給 view() 沿用警告
        self._sync_error: str | None = None  # 背景同步整個失敗時的訊息
        self._sync_lock = threading.Lock()  # 同一時間只有一個同步在跑
        self._start_lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._history_blocked: set[str] = set()  # 對帳單還沒定稿成功的券商：先不提供期初持股匯入
        if login is not None and connect is None:
            self._logged_in_at = {src.name: clock() for src in self.sources}

    @classmethod
    def from_settings(cls, settings: Settings, storage: Storage, lazy: bool = False) -> Tracker:
        """依設定建立來源；登入失敗或缺設定的來源略過並留下警告。

        lazy=True：先不登入，第一次同步時才登入（畫面用，登入要花時間，不能擋住畫面）。
        """

        def connect() -> tuple[list[TradeSource], list[str]]:
            sources: list[TradeSource] = []
            warnings: list[str] = []
            for name in settings.brokers:
                try:
                    sources.append(create_trade_source(name, settings, storage.list_trades(broker=name)))
                except Exception as e:  # noqa: BLE001 — 任何來源失敗都不能擋住其他來源
                    warnings.append(f"{name} 無法啟用：{e}")
            return sources, warnings

        def login(name: str) -> TradeSource:
            return create_trade_source(name, settings, storage.list_trades(broker=name))

        sources, warnings = ([], []) if lazy else connect()
        created: list[Tracker] = []

        def find_broker(name: str) -> TradeSource | None:
            # 每次查報價時才找：重新登入後 sources 會換成新的連線
            return next((s for s in created[0].sources if s.name == name), None) if created else None

        tracker = cls(
            storage,
            sources,
            create_quote_source(settings.quote_source, find_broker),
            settings.snapshot_seconds,
            startup_warnings=warnings,
            fees_for=settings.fees_for,
            sync_seconds=settings.sync_seconds,
            auto_opening=True,
            close_source=TwHistoryCloses() if settings.quote_source in ("taishin", "twse") else None,
            connect=connect if lazy else None,
            login=login,
            relogin_after=timedelta(hours=settings.relogin_hours) if settings.relogin_hours else None,
            relogin_on_error=settings.relogin_on_error,
        )
        created.append(tracker)
        return tracker

    def sync_due(self, now: datetime) -> bool:
        if self._last_attempt is None or self.sync_seconds <= 0:
            return True
        # 留 5 秒誤差：畫面計時器剛好到點時不會因為差幾毫秒而跳過
        return now - self._last_attempt >= timedelta(seconds=max(self.sync_seconds - 5, 0))

    def refresh(self, force: bool = False) -> RefreshResult:
        """force=True 或到了查詢時間才向券商、報價來源查詢（等查完才回傳）；否則等同 view()。"""
        if not (force or self.sync_due(self._clock())):
            return self.view()
        with self._sync_lock:
            return self._sync()

    # ---- 畫面用：背景同步，畫面不用等 ----
    @property
    def last_result(self) -> RefreshResult | None:
        """最近一次成功完成的同步結果。"""
        return self._last_result

    @property
    def syncing(self) -> bool:
        """背景同步是否還在跑。"""
        return self._thread is not None and self._thread.is_alive()

    def start_sync(self, force: bool = False) -> bool:
        """到了查詢時間（或 force）就在背景同步，馬上返回；已經在同步時不會再開一個。回傳是否新開了同步。"""
        with self._start_lock:
            if self.syncing or not (force or self.sync_due(self._clock())):
                return False
            self._thread = threading.Thread(target=self._sync_in_background, name="mymoney-sync", daemon=True)
            self._thread.start()
            return True

    def _sync_in_background(self) -> None:
        with self._sync_lock:
            try:
                self._sync()
            except Exception as e:  # noqa: BLE001 — 背景執行緒的錯誤要變成畫面上的警告，不能無聲消失
                self._sync_error = f"同步失敗，下次再試：{e}"
                self._last_attempt = self._clock()

    def view(self) -> RefreshResult:
        """只用資料庫、上次報價與上次查到的庫存重算，不向外查詢；警告沿用最近一次同步的。

        還沒同步過（沒有報價，市值暫用成本）或正在同步時，不寫入本金走勢，避免記到不完整的總價值。
        """
        last = self._last_result
        warnings = list(last.warnings if last is not None else self.startup_warnings)
        if self._sync_error:
            warnings.append(self._sync_error)
        result = RefreshResult(as_of=self._clock(), snapshot=None, warnings=warnings)
        if last is not None:
            result.stale_quotes = last.stale_quotes
        result.last_sync_at = self._last_sync
        self._check_holdings(result, run=False)
        self._build_snapshot(result, self.storage.list_trades())
        if self._last_sync is not None and not self.syncing:
            self._save_snapshot(result)
        return result

    def _sync(self) -> RefreshResult:
        """向券商與報價來源查詢一次；呼叫前要先取得 _sync_lock。

        登入過久的券商先重新登入；查詢失敗的券商重新登入後整個重查一次（成交依序號去重，重查不會重複記帳）。
        """
        if self._connect is not None:
            self.sources, self.startup_warnings = self._connect()
            self._connect = None
            if self._login is not None:
                self._logged_in_at = {src.name: self._clock() for src in self.sources}
        notes = self._relogin(self._relogin_due())
        result = self._sync_once(notes)
        if self.relogin_on_error and self._failed & set(self._logged_in_at):
            result = self._sync_once(notes + self._relogin(self._failed & set(self._logged_in_at)))
        return result

    def _relogin_due(self) -> set[str]:
        """登入超過設定時間、或上次重新登入失敗（已沒有來源）的券商。"""
        now = self._clock()
        active = {src.name for src in self.sources}
        return {
            name
            for name, at in self._logged_in_at.items()
            if name not in active or (self.relogin_after is not None and now - at >= self.relogin_after)
        }

    def _relogin(self, names: set[str]) -> list[str]:
        """重新登入指定的券商，回傳警告。只處理成功登入過的券商，避免帳密錯誤時一直重試被鎖。"""
        if self._login is None or not names:
            return []
        warnings: list[str] = []
        sources = list(self.sources)
        for name in sorted(names & set(self._logged_in_at)):
            index = next((i for i, src in enumerate(sources) if src.name == name), None)
            if index is not None:
                old = sources.pop(index)
                if isinstance(old, Closeable):
                    try:
                        old.close()
                    except Exception:  # noqa: BLE001, S110 — 舊的登入可能早已失效，登出失敗不影響重新登入
                        pass
            try:
                fresh = self._login(name)
            except Exception as e:  # noqa: BLE001
                warnings.append(f"{name} 重新登入失敗，下次同步再試：{e}")
                continue
            sources.insert(len(sources) if index is None else index, fresh)
            self._logged_in_at[name] = self._clock()
        self.sources = sources  # 換成新的清單：畫面可能同時在讀
        return warnings

    def _sync_once(self, notes: list[str]) -> RefreshResult:
        result = RefreshResult(
            as_of=self._clock(), snapshot=None, warnings=list(self.startup_warnings) + notes, synced=True
        )
        self._failed = set()
        failed = self._failed
        self._finalize_history(result)
        self._load_prestart_fees(result)
        for src in self.sources:
            try:
                result.new_trades += self.storage.add_trades(src.fetch_new_trades(), recorded_at=result.as_of)
            except Exception as e:  # noqa: BLE001
                failed.add(src.name)
                result.warnings.append(f"{src.name} 查詢成交失敗：{e}")
            result.warnings += [f"{src.name} 略過：{m}" for m in getattr(src, "skipped", [])]

        self._check_holdings(result, run=True)
        if self.auto_opening:
            self._auto_import_opening(result, failed)

        trades = self.storage.list_trades()
        held = sorted(s for s, q in holdings_by_symbol(trades).items() if q > 0)
        if held:
            try:
                fresh = self.quote_source.fetch_quotes(held)
            except Exception as e:  # noqa: BLE001
                fresh = {}
                result.warnings.append(f"報價更新失敗，暫用上次報價：{e}")
            result.warnings += getattr(self.quote_source, "warnings", [])
            self._quotes = {**self._quotes, **fresh}  # 換成新的 dict：畫面可能同時在讀
            result.stale_quotes = tuple(s for s in held if s not in fresh and s in self._quotes)

        result.as_of = self._clock()
        self._post_rebates(trades, result.as_of)  # 要在收盤補值之前：退回日之後的補值才會含已退的折讓
        self._backfill_closes(result)
        self._build_snapshot(result, trades)
        self._save_snapshot(result)
        self._save_names(trades)
        self._last_sync = self._last_attempt = result.last_sync_at = result.as_of
        self._sync_error = None
        self._last_result = result
        return result

    def _save_names(self, trades: list[Trade]) -> None:
        """記住報價與券商庫存帶回的股名；成交過但還沒有股名的代號（多半已賣光）另外補查。

        股名只影響顯示，查不到或查詢失敗都不出警告，隔天或重開程式後再試。
        """
        found = {p.symbol: p.name for positions in self._positions.values() for p in positions if p.name}
        found |= {s: q.name for s, q in self._quotes.items() if q.name}
        known = self.storage.stock_names().keys() | found.keys()
        today = self._clock().date()
        missing = sorted({t.symbol for t in trades} - known)
        missing = [s for s in missing if self._names_tried.get(s) != today]
        if missing:
            self._names_tried.update(dict.fromkeys(missing, today))
            try:
                found |= {s: q.name for s, q in self.quote_source.fetch_quotes(missing).items() if q.name}
            except Exception:  # noqa: BLE001, S110 — 只是補顯示用的股名，不能影響同步
                pass
        self.storage.save_stock_names(found)

    def _build_snapshot(self, result: RefreshResult, trades: list[Trade]) -> None:
        quotes = self._quotes
        result.as_of = self._clock()  # 取在報價之後，剛抓到的報價才不會被當成未來資料
        result.pending_rebates = self._post_rebates(trades, result.as_of)
        try:
            receivable = sum((p.amount for p in result.pending_rebates), Decimal(0))
            result.snapshot = build_snapshot(self.storage.list_cash_flows(), trades, quotes, result.as_of, receivable)
        except LedgerError as e:
            result.ledger_error = str(e)

    def _save_snapshot(self, result: RefreshResult) -> None:
        if result.snapshot is not None and (
            result.new_trades or self._last_saved is None or result.as_of - self._last_saved >= self._snapshot_every
        ):
            self.storage.save_snapshot(result.snapshot)
            self._last_saved = result.as_of

    # ---- 收盤補值：沒開程式的日子用歷史收盤價估當天收盤總價值 ----
    def _backfill_closes(self, result: RefreshResult) -> None:
        """開始記帳後、到昨天為止，沒有收盤後紀錄的交易日補一筆 13:30 的估計值（來源標 close_est）。

        持股與現金用當天收盤前的成交與本金異動（已用對帳單定稿），股價用當天收盤價。
        處理過的日子記在資料庫，之後不再查；查詢失敗下次同步重試。
        """
        if self.close_source is None:
            return
        history = self.storage.equity_history()
        if not history:
            return
        yesterday = result.as_of.date() - timedelta(days=1)
        checked = self.storage.closes_checked_through()
        start = checked + timedelta(days=1) if checked else history[0][0].date()
        start = max(start, yesterday - timedelta(days=MAX_HISTORY_DAYS - 1))
        if start > yesterday:
            return
        gaps = close_gap_days((row[0] for row in history), start, yesterday)
        if not gaps:
            self.storage.set_closes_checked_through(yesterday)
            return

        trades = self.storage.list_trades()
        at = {d: datetime.combine(d, MARKET_CLOSE) for d in gaps}
        held = {d: set(holdings_by_symbol(trades, as_of=at[d])) for d in gaps}
        try:
            calendar: set[date] = set()
            for y, m in sorted({(d.year, d.month) for d in gaps} | {(yesterday.year, yesterday.month)}):
                calendar |= set(self.close_source.fetch_month(CALENDAR_SYMBOL, y, m))
            closes: dict[str, dict[date, Decimal]] = {}
            for symbol in sorted(set().union(*held.values())):
                closes[symbol] = {}
                for y, m in sorted({(d.year, d.month) for d in gaps if symbol in held[d]}):
                    closes[symbol].update(self.close_source.fetch_month(symbol, y, m))
        except Exception as e:  # noqa: BLE001
            result.warnings.append(f"查詢歷史收盤價失敗，沒開程式那幾天的收盤總價值下次同步再補：{e}")
            return
        if not calendar:
            result.warnings.append("查不到交易日曆（歷史收盤價），沒開程式那幾天的收盤總價值下次同步再補")
            return

        known = max(calendar)  # 收盤資料已公布到哪一天；之後的日子先不處理（不能當成休市）
        flows = self.storage.list_cash_flows()
        prestart = self.storage.prestart_fees()
        for d in gaps:
            if d > known:
                break
            if d not in calendar:  # 休市日
                continue
            quotes: dict[str, Quote] = {}
            for symbol in sorted(held[d]):
                price = close_on(closes.get(symbol, {}), d)
                if price is None:
                    result.warnings.append(f"查不到 {symbol} 在 {d} 的收盤價，當天收盤總價值以成本估計")
                    continue
                quotes[symbol] = Quote(symbol, price, at[d])
            try:
                receivable = rebate_receivable_at(trades, at[d], self._fees_for, prestart)
                snapshot = build_snapshot(flows, trades, quotes, at[d], receivable)
            except LedgerError as e:
                result.warnings.append(f"{d} 的收盤總價值無法估計：{e}")
                continue
            self.storage.save_snapshot(snapshot, source=SOURCE_CLOSE_EST)
            result.closes_filled.append(d)
        self.storage.set_closes_checked_through(min(known, yesterday))

    # ---- 對帳單定稿：補回沒開程式的日子 ----
    def history_start(self) -> date | None:
        """從哪一天開始用對帳單定稿：第一筆本金的日期；本金記在開盤（9:00）之後就從隔天開始。

        開始記帳前的成交已經反映在期初本金與期初持股裡，不能再補，否則會重複。
        """
        flows = self.storage.list_cash_flows()
        if not flows:
            return None
        first = min(f.occurred_at for f in flows)
        return first.date() if first.time() <= MARKET_OPEN else first.date() + timedelta(days=1)

    def _finalize_history(self, result: RefreshResult) -> None:
        """把開始記帳後、到昨天為止還沒定稿的日子，用券商對帳單（實際手續費、稅）取代即時成交。

        每家券商只在有沒定稿的日子時查一次對帳單；查詢失敗會在下次同步重試。
        """
        floor = self.history_start()
        yesterday = result.as_of.date() - timedelta(days=1)
        for src in self.sources:
            if not isinstance(src, HistorySource):
                continue
            done = self.storage.finalized_through(src.name)
            start = done + timedelta(days=1) if done else floor
            if start is None or start > yesterday:
                self._history_blocked.discard(src.name)
                continue
            if (yesterday - start).days >= MAX_HISTORY_DAYS:
                start = yesterday - timedelta(days=MAX_HISTORY_DAYS - 1)
                result.warnings.append(f"{src.name} 超過 {MAX_HISTORY_DAYS} 天沒有同步，只補最近 {MAX_HISTORY_DAYS} 天")
            try:
                history = src.fetch_history(start, yesterday)
                end = self._safe_end(src.name, start, yesterday, history, result)
                if end < start:
                    self._history_blocked.add(src.name)
                    continue
                kept = [t for t in history if t.traded_at.date() <= end]
                written = self.storage.replace_history(src.name, start, end, kept, recorded_at=result.as_of)
            except Exception as e:  # noqa: BLE001
                self._failed.add(src.name)
                self._history_blocked.add(src.name)
                result.warnings.append(f"{src.name} 查詢對帳單失敗，{start}～{yesterday} 下次同步再補：{e}")
                continue
            if end == yesterday:
                self._history_blocked.discard(src.name)
            else:
                self._history_blocked.add(src.name)
            result.finalized.append(FinalizedRange(src.name, start, end, written))
            result.warnings += [f"{src.name} 對帳單略過：{m}" for m in getattr(src, "skipped", [])]

    def prestart_months(self, broker: str) -> tuple[date, date, list[str]] | None:
        """開始記帳前、折讓還沒退回的月份與要查的日期範圍。

        月退在隔月 rebate_day 退回；退回日晚於第一筆本金時間的月份（通常是記帳當月與上個月），
        它的折讓還沒進到你輸入的交割戶餘額，要從對帳單把那段期間已付的手續費找回來。
        """
        s = self._fees_for(broker)
        flows = self.storage.list_cash_flows()
        first_day = self.history_start()
        if not s.monthly_rebate or not flows or first_day is None:
            return None
        start_at = min(f.occurred_at for f in flows)
        y, m = start_at.year, start_at.month
        candidates = [(y - 1, 12) if m == 1 else (y, m - 1), (y, m)]
        months = []
        for cy, cm in candidates:
            ny, nm = (cy + 1, 1) if cm == 12 else (cy, cm + 1)
            if datetime(ny, nm, s.rebate_day) > start_at:
                months.append((cy, cm))
        if not months:
            return None
        return date(*months[0], 1), first_day - timedelta(days=1), [f"{cy:04d}-{cm:02d}" for cy, cm in months]

    def _load_prestart_fees(self, result: RefreshResult) -> None:
        """每家月退制券商只查一次對帳單（成功後存起來）；失敗下次同步再試。"""
        for src in self.sources:
            if not isinstance(src, HistorySource) or self.storage.prestart_fees(src.name):
                continue
            plan = self.prestart_months(src.name)
            if plan is None:
                continue
            start, end, months = plan
            totals = dict.fromkeys(months, Decimal(0))
            try:
                if start <= end:
                    for t in src.fetch_history(start, end):
                        key = f"{t.traded_at:%Y-%m}"
                        if key in totals:
                            totals[key] += t.fee
            except Exception as e:  # noqa: BLE001
                self._failed.add(src.name)
                result.warnings.append(f"{src.name} 查詢記帳前手續費失敗，待退折讓暫時少算，下次同步再補：{e}")
                continue
            self.storage.save_prestart_fees(src.name, totals)

    def _safe_end(self, broker: str, start: date, end: date, history: list[Trade], result: RefreshResult) -> date:
        """帳上有即時成交、對帳單卻沒有那天的資料（券商還沒產生），只定稿到前一天，避免把成交換成空白。"""
        history_days = {t.traded_at.date() for t in history}
        live_days = {
            t.traded_at.date()
            for t in self.storage.list_trades(broker=broker)
            if not (t.is_manual or t.is_opening) and start <= t.traded_at.date() <= end
        }
        missing = sorted(live_days - history_days)
        if not missing:
            return end
        result.warnings.append(f"{broker} 對帳單還沒有 {missing[0]} 的成交，那天先保留即時成交，下次同步再定稿")
        return missing[0] - timedelta(days=1)

    def _post_rebates(self, trades: list[Trade], now: datetime) -> list[MonthlyRebate]:
        """到了退回日的月份自動記一筆「手續費退佣」；成交有增刪時跟著重算。回傳還沒到期的月份。"""
        existing = {f.flow_id: f for f in self.storage.list_cash_flows() if f.flow_id.startswith(AUTO_REBATE_PREFIX)}
        due: set[str] = set()
        pending: list[MonthlyRebate] = []
        prestart = self.storage.prestart_fees()
        for r in monthly_rebates((t for t in trades if t.traded_at <= now), self._fees_for, prestart):
            if r.pay_at > now:
                pending.append(r)
                continue
            if r.amount <= 0:
                continue
            due.add(r.flow_id)
            old = existing.get(r.flow_id)
            if old is None or old.amount != r.amount or old.occurred_at != r.pay_at:
                self.storage.upsert_cash_flow(CashFlow(r.flow_id, CashFlowKind.FEE_REBATE, r.amount, r.pay_at, r.note))
        for flow_id in existing.keys() - due:  # 對應的成交被刪掉、或改回日扣
            self.storage.delete_cash_flow(flow_id)
        return pending

    def _check_holdings(self, result: RefreshResult, run: bool) -> None:
        """有向券商查詢的那次才查庫存；每次都拿最近一次查到的庫存和最新帳本比對（匯入、手動輸入後立即反映）。"""
        if run:
            self._fresh_positions = set()
            for src in self.sources:
                if not isinstance(src, (HoldingsSource, PositionSource)):
                    continue
                try:
                    broker_qty = self._fetch_broker_qty(src)
                except Exception as e:  # noqa: BLE001
                    self._failed.add(src.name)
                    result.warnings.append(f"{src.name} 查詢庫存失敗：{e}")
                    continue
                if broker_qty is not None:
                    self._broker_qty = {**self._broker_qty, src.name: broker_qty}
            self._holdings_checked_at = result.as_of
        diffs: list[HoldingsDiff] = []
        for broker, broker_qty in sorted(self._broker_qty.items()):
            ledger_qty = holdings_by_symbol(self.storage.list_trades(broker=broker))
            for symbol in sorted(set(broker_qty) | set(ledger_qty)):
                a, b = ledger_qty.get(symbol, 0), broker_qty.get(symbol, 0)
                if a != b:
                    diffs.append(HoldingsDiff(broker, symbol, a, b))
        result.holdings_diffs = diffs
        result.holdings_checked_at = self._holdings_checked_at

    def _fetch_broker_qty(self, src: TradeSource) -> dict[str, int] | None:
        """有成本資料的來源同時保存庫存明細，給匯入期初持股使用。"""
        if isinstance(src, PositionSource):
            positions = src.fetch_positions()
            if positions is None:
                return None
            self._positions = {**self._positions, src.name: positions}
            self._fresh_positions.add(src.name)
            return {p.symbol: p.quantity for p in positions}
        return src.fetch_holdings() if isinstance(src, HoldingsSource) else None

    # ---- 期初持股 ----
    def opening_plans(self) -> list[OpeningPlan]:
        """依最近一次對帳的券商庫存，列出帳本少記的股數（只補多出來的部分，不處理帳本比券商多的情況）。"""
        plans: list[OpeningPlan] = []
        for broker, positions in sorted(self._positions.items()):
            if broker in self._history_blocked:  # 過去的成交還沒補齊，現在補期初會把它們算進去，之後重複
                continue
            ledger_qty = holdings_by_symbol(self.storage.list_trades(broker=broker))
            for p in positions:
                missing = p.quantity - ledger_qty.get(p.symbol, 0)
                if missing <= 0:
                    continue
                cost = p.cost if missing == p.quantity else (p.cost * missing / p.quantity).quantize(Decimal("0.01"))
                plans.append(OpeningPlan(broker, p.symbol, p.name, missing, cost, p.avg_price))
        return plans

    def _auto_import_opening(self, result: RefreshResult, failed: set[str]) -> None:
        """第一次查到某券商庫存時自動補期初持股。只用這次剛查到的庫存，且這家這次查成交沒失敗，
        避免把沒抓到的今日成交當成期初。已有期初持股的券商不再自動補，之後的差異留給使用者判斷。"""
        has_opening = {t.broker for t in self.storage.list_trades() if t.is_opening}
        plans = [
            p
            for p in self.opening_plans()
            if p.broker in self._fresh_positions and p.broker not in failed and p.broker not in has_opening
        ]
        if plans:
            result.opening_imported = self.import_opening(plans)
            self._check_holdings(result, run=False)

    def opening_time(self) -> datetime:
        """期初持股記在帳本最早一筆紀錄的時間（通常是期初本金），沒有紀錄時用現在。"""
        times = [f.occurred_at for f in self.storage.list_cash_flows()]
        times += [t.traded_at for t in self.storage.list_trades()]
        return min(times) if times else self._clock()

    def import_opening(self, plans: Sequence[OpeningPlan]) -> list[Trade]:
        """把期初持股寫進帳本：每檔一筆買進加一筆等額投入本金（剩餘資金不變）。回傳新增的成交。

        寫入前依最新帳本重算差額，超過目前缺少股數的計畫略過，重複按或用到舊畫面都不會重複記帳。
        """
        at = self.opening_time()
        missing = {(p.broker, p.symbol): p.quantity for p in self.opening_plans()}
        existing = {(t.broker, t.trade_id) for t in self.storage.list_trades() if t.is_opening}
        added: list[Trade] = []
        for plan in plans:
            if plan.quantity > missing.get((plan.broker, plan.symbol), 0):
                continue
            missing[(plan.broker, plan.symbol)] -= plan.quantity
            n = 1
            while (plan.broker, f"{OPENING_ID_PREFIX}{plan.symbol}-{n}") in existing:
                n += 1
            trade = plan.to_trade(f"{OPENING_ID_PREFIX}{plan.symbol}-{n}", at)
            if self.storage.add_opening(trade, recorded_at=self._clock()):
                existing.add((trade.broker, trade.trade_id))
                added.append(trade)
        return added

    # ---- 記帳前歷年明細 ----
    def plan_history_import(self, events: Sequence[HistoryEvent]) -> HistoryImportPlan:
        flows = self.storage.list_cash_flows()
        start_amount = prestart_gain_amount(flows, Decimal(0))
        start = start_amount[0] if start_amount else None
        used = [e for e in events if start is None or e.day < start.date()]
        net = sum((e.deposit_change for e in used), Decimal(0))
        income = sum((e.equity_change - e.deposit_change for e in used), Decimal(0))
        opening = start_amount[1] if start_amount else Decimal(0)
        return HistoryImportPlan(
            events=used,
            net_deposit=net,
            income=income,
            start=start,
            opening_deposit=opening,
            prestart_gain=opening - net if start else Decimal(0),
            late_events=len(events) - len(used),
        )

    def apply_history_import(self, plan: HistoryImportPlan) -> None:
        """寫入歷年明細與記帳前累計損益：本金變成歷年實際投入的本金，剩餘資金與總價值不變。"""
        prestart = None
        if plan.start is not None and plan.prestart_gain != 0:
            prestart = CashFlow(
                PRESTART_GAIN_ID,
                CashFlowKind.PRESTART_GAIN,
                plan.prestart_gain,
                plan.start,
                f"記帳前累計損益（期初 {plan.opening_deposit:,.0f} − 歷年投入本金 {plan.net_deposit:,.0f}）",
            )
        self.storage.import_history(plan.events, prestart)

    def full_daily(self) -> list[DailyRow]:
        """完整走勢：記帳前（成本口徑，來自歷年明細）接上記帳後每天最後一筆紀錄。"""
        flows = self.storage.list_cash_flows()
        start = min((f.occurred_at for f in flows), default=None)
        history = history_points(self.storage.list_history_events())
        return merge_history(history, self.storage.daily_equity(), start.date() if start else None)

    def yearly_gains(self, snapshot: PortfolioSnapshot) -> list[YearGain]:
        return yearly_gains(self.full_daily(), snapshot.as_of.date(), snapshot.total_equity, snapshot.net_deposit)

    def monthly_gains(self, snapshot: PortfolioSnapshot, year: int) -> list[MonthGain]:
        return monthly_gains(
            self.full_daily(), year, snapshot.as_of.date(), snapshot.total_equity, snapshot.net_deposit
        )

    def close(self) -> None:
        for src in self.sources:
            if isinstance(src, Closeable):
                src.close()
