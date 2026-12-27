"""Single-instrument paper account. No exchange order submission."""
from dataclasses import dataclass, asdict
from datetime import datetime
from decimal import Decimal
from typing import Literal
from uuid import uuid4

from pydantic import BaseModel, Field, model_validator

from app.models.market import Candle

D = Decimal
Side = Literal["long", "short"]


class AccountConfig(BaseModel):
    balance: Decimal = Field(default=D("1000"), gt=0, le=1000000000)
    fee_rate: Decimal = Field(default=D("0.00055"), ge=0, le=D("0.01"))


class OrderRequest(BaseModel):
    side: Side
    kind: Literal["market", "limit", "stop"] = "market"
    margin: Decimal = Field(gt=0, le=1000000000)
    leverage: int = Field(default=1, ge=1, le=100)
    price: Decimal | None = Field(default=None, gt=0)
    stop_loss: Decimal | None = Field(default=None, gt=0)
    take_profit: Decimal | None = Field(default=None, gt=0)

    @model_validator(mode="after")
    def validate_order(self):
        if self.kind != "market" and self.price is None:
            raise ValueError("Trigger price required")
        return self


@dataclass
class Order:
    id: str
    request: OrderRequest
    created_at: datetime
    status: str = "pending"
    reason: str = ""


@dataclass
class Position:
    side: Side
    entry: Decimal
    quantity: Decimal
    margin: Decimal
    leverage: int
    entry_fee: Decimal
    opened_at: datetime
    stop_loss: Decimal | None
    take_profit: Decimal | None
    order_id: str


class TradingEngine:
    """One position and one entry order at a time; isolated paper margin."""

    def __init__(self, config: AccountConfig, now: datetime, mark: Decimal | None = None):
        self.config = config
        self.cash = config.balance
        self.mark = mark
        self.position: Position | None = None
        self.orders: list[Order] = []
        self.trades: list[dict] = []
        self.last_time = now
        self.close_requested_at: datetime | None = None

    def pending(self):
        return next((o for o in self.orders if o.status == "pending"), None)

    def submit(self, request: OrderRequest, now: datetime):
        if self.position or self.pending():
            raise ValueError("Only one position or pending entry is supported")
        if len(self.orders) >= 10000:
            raise ValueError("Order history limit reached")
        required = request.margin * (1 + request.leverage * self.config.fee_rate)
        if required > self.cash:
            raise ValueError("Insufficient available balance")
        reference = request.price if request.kind != "market" else self.mark
        if reference is not None:
            self._validate_levels(request.side, reference, request.stop_loss, request.take_profit)
        order = Order(uuid4().hex, request, now)
        self.orders.append(order)
        return order

    @staticmethod
    def _validate_levels(side, entry, sl, tp):
        if side == "long":
            valid = (sl is None or sl < entry) and (tp is None or tp > entry)
        else:
            valid = (sl is None or sl > entry) and (tp is None or tp < entry)
        if not valid:
            raise ValueError("SL/TP must be on the correct side of entry")

    def cancel(self, order_id):
        order = self.pending()
        if order is None or order.id != order_id:
            raise ValueError("Pending order not found")
        order.status = "cancelled"

    def request_close(self, now):
        if self.position is None:
            raise ValueError("No open position")
        self.close_requested_at = now

    def _fill_price(self, order, op, hi, lo):
        r = order.request
        if r.kind == "market":
            return op
        p = r.price
        if r.kind == "limit":
            if r.side == "long" and lo <= p:
                return min(op, p)
            if r.side == "short" and hi >= p:
                return max(op, p)
        if r.kind == "stop":
            if r.side == "long" and hi >= p:
                return max(op, p)
            if r.side == "short" and lo <= p:
                return min(op, p)
        return None

    def _open(self, order, price, now):
        r = order.request
        try:
            self._validate_levels(r.side, price, r.stop_loss, r.take_profit)
        except ValueError:
            order.status, order.reason = "rejected", "Gap invalidated SL/TP"
            return
        notional = r.margin * r.leverage
        fee = notional * self.config.fee_rate
        if r.margin + fee > self.cash:
            order.status, order.reason = "rejected", "Insufficient balance"
            return
        self.cash -= r.margin + fee
        self.position = Position(r.side, price, notional / price, r.margin, r.leverage,
                                 fee, now, r.stop_loss, r.take_profit, order.id)
        order.status = "filled"

    def _close(self, price, now, reason):
        p = self.position
        direction = 1 if p.side == "long" else -1
        gross = (price - p.entry) * p.quantity * direction
        fee = price * p.quantity * self.config.fee_rate
        # Simplified isolated collateral model; no negative account balance.
        returned = max(D(0), p.margin + gross - fee)
        self.cash += returned
        self.trades.append({**asdict(p), "exit": price, "closed_at": now,
                            "exit_fee": fee, "gross_pnl": gross,
                            "net_pnl": returned - p.margin - p.entry_fee, "reason": reason})
        self.position = None
        self.close_requested_at = None

    def on_candle(self, candle: Candle):
        if candle.close_time <= self.last_time:
            return
        self.last_time = candle.close_time
        op, hi, lo, close = map(lambda x: D(str(x)), (candle.open, candle.high, candle.low, candle.close))
        if min(op, hi, lo, close) <= 0:
            raise ValueError("Nonpositive trading price")
        self.mark = close
        p = self.position
        if p and self.close_requested_at is not None and candle.open_time >= self.close_requested_at:
            self._close(op, candle.close_time, "manual")
        p = self.position
        if p:
            # OHLC does not reveal intrabar ordering. Stop wins over target.
            sl, tp = p.stop_loss, p.take_profit
            if p.side == "long":
                if sl is not None and lo <= sl:
                    self._close(min(op, sl), candle.close_time, "stop_loss")
                elif tp is not None and hi >= tp:
                    self._close(max(op, tp), candle.close_time, "take_profit")
            else:
                if sl is not None and hi >= sl:
                    self._close(max(op, sl), candle.close_time, "stop_loss")
                elif tp is not None and lo <= tp:
                    self._close(min(op, tp), candle.close_time, "take_profit")
        order = self.pending()
        if order and not self.position and candle.open_time >= order.created_at:
            price = self._fill_price(order, op, hi, lo)
            if price is not None:
                self._open(order, price, candle.close_time)
                # Conservative same-bar stop, never same-bar target:
                # the favorable extreme may have preceded entry.
                p = self.position
                if p and p.stop_loss is not None:
                    if p.side == "long" and lo <= p.stop_loss:
                        self._close(p.stop_loss, candle.close_time, "stop_loss")
                    elif p.side == "short" and hi >= p.stop_loss:
                        self._close(p.stop_loss, candle.close_time, "stop_loss")

    def snapshot(self):
        p = self.position
        unrealized = D(0)
        if p and self.mark is not None:
            unrealized = (self.mark - p.entry) * p.quantity * (1 if p.side == "long" else -1)
        pending = self.pending()
        reserved = pending.request.margin * (1 + pending.request.leverage * self.config.fee_rate) if pending else D(0)
        return {"initial_balance": self.config.balance, "cash": self.cash,
                "available": self.cash - reserved, "reserved": reserved,
                "equity": self.cash + (p.margin + unrealized if p else D(0)),
                "unrealized_pnl": unrealized, "mark": self.mark,
                "position": asdict(p) if p else None,
                "pending": asdict(pending) if pending else None,
                "orders": [asdict(o) for o in self.orders[-100:]],
                "trades": self.trades[-100:], "trade_count": len(self.trades),
                "realized_pnl": sum((t["net_pnl"] for t in self.trades), D(0)),
                "close_pending": self.close_requested_at is not None}
