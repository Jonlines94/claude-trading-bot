"""Broker adapter contract. The order manager talks only to this interface; adapters translate it to
one broker. Order instructions are strict schemas — an agent can only produce an OrderIntent, never
an arbitrary API call."""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Literal

from pydantic import BaseModel, Field, field_validator, model_validator

SYMBOL = re.compile(r"^[A-Z]{1,5}([.-][A-Z]{1,2})?$")


class BrokerError(RuntimeError):
    """The broker refused the request (validation, insufficient funds, …). State is known."""


class BrokerUnavailable(RuntimeError):
    """Network/timeout/5xx: the outcome of the last request is UNKNOWN until checked."""


class OrderIntent(BaseModel):
    model_config = {"extra": "forbid"}
    symbol: str
    side: Literal["buy", "sell"]
    qty: int = Field(gt=0, le=100_000)
    type: Literal["market", "limit", "stop", "stop_limit"] = "limit"
    tif: Literal["day", "gtc", "opg", "cls"] = "day"
    limit_price: float | None = Field(default=None, gt=0)
    stop_price: float | None = Field(default=None, gt=0)
    stop_loss: float | None = Field(default=None, gt=0)      # protective stop (bracket / OTO leg)
    take_profit: float | None = Field(default=None, gt=0)
    client_order_id: str = Field(min_length=8, max_length=48, pattern=r"^[A-Za-z0-9_-]+$")
    strategy: str = "manual"
    proposal_id: str | None = None
    purpose: Literal["entry", "exit", "stop", "target", "reduce", "manual"] = "entry"
    decision_price: float | None = Field(default=None, gt=0)

    @field_validator("symbol")
    @classmethod
    def _sym(cls, v):
        v = v.upper().strip()
        if not SYMBOL.match(v):
            raise ValueError("invalid US equity symbol")
        return v

    @model_validator(mode="after")
    def _prices(self):
        if self.type in ("limit", "stop_limit") and not self.limit_price:
            raise ValueError("limit price required")
        if self.type in ("stop", "stop_limit") and not self.stop_price:
            raise ValueError("stop price required")
        if self.side == "buy" and self.stop_loss and self.limit_price and self.stop_loss >= self.limit_price:
            raise ValueError("protective stop must be below a buy's limit price")
        if self.side == "buy" and self.take_profit and self.limit_price and self.take_profit <= self.limit_price:
            raise ValueError("take-profit must be above a buy's limit price")
        return self


@dataclass
class BrokerOrder:
    broker_order_id: str
    client_order_id: str
    symbol: str
    side: str
    qty: float
    type: str
    status: str            # normalised: new, accepted, partially_filled, filled, cancelled, rejected, expired, pending_cancel
    filled_qty: float = 0.0
    filled_avg_price: float | None = None
    limit_price: float | None = None
    stop_price: float | None = None
    submitted_at: str | None = None
    updated_at: str | None = None
    legs: list = field(default_factory=list)
    raw: dict = field(default_factory=dict)


@dataclass
class Account:
    account_id: str
    equity: float
    cash: float
    buying_power: float
    currency: str = "USD"
    status: str = "ACTIVE"
    trading_blocked: bool = False
    pattern_day_trader: bool = False
    last_equity: float | None = None      # equity at the previous close (for daily P&L)
    raw: dict = field(default_factory=dict)


@dataclass
class Position:
    symbol: str
    qty: float
    avg_entry_price: float
    market_price: float | None = None
    unrealized_pl: float | None = None


@dataclass
class Fill:
    id: str
    client_order_id: str | None
    broker_order_id: str
    symbol: str
    side: str
    qty: float
    price: float
    ts: str


TERMINAL = {"filled", "cancelled", "rejected", "expired"}
OPEN = {"new", "accepted", "partially_filled", "pending_cancel", "pending_new", "submitted"}


class Broker:
    name = "base"
    mode = "simulated"

    def account(self) -> Account: ...
    def positions(self) -> list[Position]: ...
    def open_orders(self) -> list[BrokerOrder]: ...
    def orders(self, status: str = "all", limit: int = 200) -> list[BrokerOrder]: ...
    def get_by_client_id(self, client_order_id: str) -> BrokerOrder | None: ...
    def submit(self, intent: OrderIntent) -> BrokerOrder: ...
    def cancel(self, broker_order_id: str) -> None: ...
    def fills(self, since_iso: str | None = None) -> list[Fill]: ...
    def clock(self) -> dict: ...
    def asset(self, symbol: str) -> dict | None: ...
    def describe(self) -> dict:
        return {"broker": self.name, "mode": self.mode}
