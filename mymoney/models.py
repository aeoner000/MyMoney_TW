"""資料契約：券商來源與帳本之間交接的資料格式。金額一律用 Decimal。"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from enum import StrEnum


class Side(StrEnum):
    BUY = "BUY"
    SELL = "SELL"


class CashFlowKind(StrEnum):
    DEPOSIT = "DEPOSIT"  # 投入本金
    WITHDRAW = "WITHDRAW"  # 提出本金


@dataclass(frozen=True, slots=True)
class Trade:
    """一筆成交。fee、tax 以券商回報的實際金額為準。"""

    broker: str
    trade_id: str  # 券商成交序號；與 broker 合併為唯一鍵，用來防止重複寫入
    symbol: str
    side: Side
    quantity: int  # 股數（一張 = 1000 股）
    price: Decimal
    fee: Decimal
    tax: Decimal
    traded_at: datetime

    @property
    def gross_amount(self) -> Decimal:
        return self.price * self.quantity

    @property
    def cash_change(self) -> Decimal:
        """這筆成交讓現金增加（正）或減少（負）多少。"""
        if self.side is Side.BUY:
            return -(self.gross_amount + self.fee + self.tax)
        return self.gross_amount - self.fee - self.tax


@dataclass(frozen=True, slots=True)
class CashFlow:
    flow_id: str
    kind: CashFlowKind
    amount: Decimal  # 一律正數，方向由 kind 決定
    occurred_at: datetime
    note: str = ""

    @property
    def signed_amount(self) -> Decimal:
        return self.amount if self.kind is CashFlowKind.DEPOSIT else -self.amount


@dataclass(frozen=True, slots=True)
class Quote:
    symbol: str
    price: Decimal
    quoted_at: datetime


@dataclass(frozen=True, slots=True)
class Position:
    symbol: str
    quantity: int
    avg_cost: Decimal  # 含買進手續費的每股平均成本
    market_price: Decimal | None = None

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
    net_deposit: Decimal  # 投入本金淨額
    cash: Decimal  # 買入後剩餘資金
    positions: tuple[Position, ...]
    realized_pnl: Decimal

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
        """目前本金價值 = 現金 + 持股市值。"""
        return self.cash + self.market_value

    @property
    def total_return(self) -> Decimal:
        return self.total_equity - self.net_deposit

    @property
    def total_return_pct(self) -> Decimal | None:
        if self.net_deposit == 0:
            return None
        return self.total_return / self.net_deposit * 100
