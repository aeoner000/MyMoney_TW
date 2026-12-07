"""資料格式：券商來源、帳本、儲存與畫面之間交接的資料。金額一律用 Decimal。"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from enum import StrEnum

MANUAL_ID_PREFIX = "manual-"  # 手動輸入的成交序號開頭；只有這類成交可以從畫面刪除
AUTO_REBATE_PREFIX = "auto-rebate-"  # 系統依規則自動產生的手續費退佣（本金異動編號開頭）
OPENING_ID_PREFIX = "opening-"  # 從券商庫存匯入的期初持股（成交序號與對應的本金異動編號開頭）


class Side(StrEnum):
    BUY = "BUY"
    SELL = "SELL"


class CashFlowKind(StrEnum):
    DEPOSIT = "DEPOSIT"  # 投入本金
    WITHDRAW = "WITHDRAW"  # 提出本金
    DIVIDEND = "DIVIDEND"  # 現金股利：增加現金，但不算投入本金
    FEE_REBATE = "FEE_REBATE"  # 手續費退佣（月退制券商每月退回的折扣差額）：增加現金，不算投入本金


@dataclass(frozen=True, slots=True)
class Trade:
    """一筆成交（現股）。quantity 一律是股數，不是張數。"""

    broker: str  # taishin、kgi、other、mock
    trade_id: str  # 與 broker 合併為唯一鍵，重複同步不會重複記帳
    symbol: str
    side: Side
    quantity: int
    price: Decimal
    fee: Decimal
    tax: Decimal
    traded_at: datetime
    fees_estimated: bool = False  # True：手續費、交易稅是依費率估算，不是券商回報值

    @property
    def gross_amount(self) -> Decimal:
        return self.price * self.quantity

    @property
    def cash_change(self) -> Decimal:
        """這筆成交讓現金增加（正）或減少（負）多少。"""
        if self.side is Side.BUY:
            return -(self.gross_amount + self.fee + self.tax)
        return self.gross_amount - self.fee - self.tax

    @property
    def is_manual(self) -> bool:
        return self.trade_id.startswith(MANUAL_ID_PREFIX)

    @property
    def is_opening(self) -> bool:
        """開始記帳前就持有、從券商庫存匯入的期初持股。"""
        return self.trade_id.startswith(OPENING_ID_PREFIX)


def opening_flow_id(broker: str, trade_id: str) -> str:
    """期初持股對應的「投入本金」編號；與成交一起新增、一起刪除。"""
    return f"{OPENING_ID_PREFIX}{broker}-{trade_id.removeprefix(OPENING_ID_PREFIX)}"


@dataclass(frozen=True, slots=True)
class BrokerPosition:
    """券商庫存的一檔現股。cost 為券商算的總成本（成交金額 + 買進手續費）。"""

    symbol: str
    quantity: int  # 股數
    cost: Decimal
    avg_price: Decimal  # 平均成交價（不含手續費）
    name: str = ""


@dataclass(frozen=True, slots=True)
class CashFlow:
    flow_id: str
    kind: CashFlowKind
    amount: Decimal  # 一律正數，方向由 kind 決定
    occurred_at: datetime
    note: str = ""

    @property
    def cash_change(self) -> Decimal:
        return -self.amount if self.kind is CashFlowKind.WITHDRAW else self.amount

    @property
    def deposit_change(self) -> Decimal:
        """對「投入本金」的影響；股利、退佣是投資收益，不算投入。"""
        match self.kind:
            case CashFlowKind.DEPOSIT:
                return self.amount
            case CashFlowKind.WITHDRAW:
                return -self.amount
        return Decimal(0)


@dataclass(frozen=True, slots=True)
class Quote:
    symbol: str
    price: Decimal
    quoted_at: datetime
    name: str = ""


@dataclass(frozen=True, slots=True)
class Position:
    symbol: str
    quantity: int
    avg_cost: Decimal  # 含買進手續費的每股平均成本
    market_price: Decimal | None = None
    name: str = ""

    @property
    def cost_basis(self) -> Decimal:
        return self.avg_cost * self.quantity

    @property
    def market_value(self) -> Decimal | None:
        if self.market_price is None:
            return None
        return self.market_price * self.quantity

    @property
    def unrealized_pnl(self) -> Decimal | None:
        mv = self.market_value
        return None if mv is None else mv - self.cost_basis


@dataclass(frozen=True, slots=True)
class PortfolioSnapshot:
    as_of: datetime
    net_deposit: Decimal  # 投入本金淨額（投入 − 提出）
    cash: Decimal  # 買入後剩餘資金
    positions: tuple[Position, ...]
    realized_pnl: Decimal  # 已實現價差損益（已扣手續費、交易稅）
    dividend_income: Decimal = Decimal(0)
    fee_rebates: Decimal = Decimal(0)  # 已退回（已加進剩餘資金）的手續費折讓
    rebate_receivable: Decimal = Decimal(0)  # 還沒到退回日的手續費折讓：不算剩餘資金，但算本金價值

    @property
    def market_value(self) -> Decimal:
        """持股市值；缺報價的持股以成本計，避免總值突然歸零。"""
        return sum(
            (p.market_value if p.market_value is not None else p.cost_basis for p in self.positions),
            Decimal(0),
        )

    @property
    def unrealized_pnl(self) -> Decimal:
        return sum((p.unrealized_pnl or Decimal(0) for p in self.positions), Decimal(0))

    @property
    def total_equity(self) -> Decimal:
        """目前本金價值（實際本金）= 剩餘資金 + 持股市值 + 待退手續費折讓。"""
        return self.cash + self.market_value + self.rebate_receivable

    @property
    def total_return(self) -> Decimal:
        return self.total_equity - self.net_deposit

    @property
    def total_return_pct(self) -> Decimal | None:
        if self.net_deposit <= 0:
            return None
        return self.total_return / self.net_deposit * 100

    @property
    def missing_quotes(self) -> tuple[str, ...]:
        return tuple(p.symbol for p in self.positions if p.market_price is None)
