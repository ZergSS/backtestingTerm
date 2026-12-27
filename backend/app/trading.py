"""Single-instrument paper account. No exchange order submission."""
from dataclasses import dataclass, asdict
from datetime import datetime
from decimal import Decimal, ROUND_DOWN
from typing import Literal
from uuid import uuid4

from pydantic import BaseModel, Field, model_validator

from app.models.market import Candle

D = Decimal
Side = Literal["long", "short"]
ProtectionMode = Literal["price", "price_pct", "margin_pct", "pnl"]


def protection_price(value, mode, side, entry, leverage, margin, quantity, target):
    if value is None or mode == "price":
        return value
    direction = (1 if side == "long" else -1) * (1 if target else -1)
    if mode == "price_pct":
        distance = entry * value / D(100)
    elif mode == "margin_pct":
        distance = entry * value / (D(100) * leverage)
    else:
        distance = value / quantity
    price = entry + direction * distance
    if price <= 0:
        raise ValueError("Protection price must be positive")
    return price


def resolve_protection(body, side, entry, leverage, margin, quantity):
    return (protection_price(body.stop_loss, body.sl_mode, side, entry, leverage, margin, quantity, False),
            protection_price(body.take_profit, body.tp_mode, side, entry, leverage, margin, quantity, True))


class ProtectionLevels(BaseModel):
    stop_loss: Decimal | None = Field(default=None, gt=0)
    take_profit: Decimal | None = Field(default=None, gt=0)
    sl_mode: ProtectionMode = "price"
    tp_mode: ProtectionMode = "price"


class AccountConfig(BaseModel):
    balance: Decimal = Field(default=D("1000"), gt=0, le=1000000000)
    fee_rate: Decimal = Field(default=D("0.00055"), ge=0, le=D("0.01"))
    maintenance_rate: Decimal = Field(default=D("0.005"), ge=0, le=D("0.1"))
    slippage_bps: Decimal = Field(default=D("0"), ge=0, le=100)
    quantity_step: Decimal = Field(default=D("0.001"), gt=0)
    min_quantity: Decimal = Field(default=D("0.001"), gt=0)
    min_notional: Decimal = Field(default=D("0"), ge=0)
    funding_rate: Decimal = Field(default=D("0"), ge=D("-0.01"), le=D("0.01"))


class OrderRequest(ProtectionLevels):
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
    funding_paid: Decimal = D(0)


class TradingEngine:
    """Multiple independent isolated lots and pending entry orders."""

    def __init__(self, config: AccountConfig, now: datetime, mark: Decimal | None = None):
        self.config = config
        self.cash = config.balance
        self.mark = mark
        self.positions: dict[str, Position] = {}
        self.orders: list[Order] = []
        self.active_orders: dict[str, Order] = {}
        self.trades: list[dict] = []
        self.last_time = now
        self.close_requests: dict[str, tuple[datetime, Decimal]] = {}

    @property
    def position(self):
        return next(iter(self.positions.values()), None)

    def pending_orders(self):
        return list(self.active_orders.values())

    def reserved(self):
        return sum((o.request.margin * (1 + o.request.leverage * self.config.fee_rate) for o in self.pending_orders()), D(0))

    def pending(self):
        return next(iter(self.active_orders.values()), None)

    def submit(self, request: OrderRequest, now: datetime):
        if len(self.positions) + len(self.pending_orders()) >= 100:
            raise ValueError("Maximum 100 active lots and orders")
        if D(1) / request.leverage <= self.config.maintenance_rate + self.config.fee_rate:
            raise ValueError("Leverage too high for configured maintenance margin")
        if len(self.orders) >= 10000:
            raise ValueError("Order history limit reached")
        required = request.margin * (1 + request.leverage * self.config.fee_rate)
        if required > self.cash - self.reserved():
            raise ValueError("Insufficient available balance")
        reference = request.price if request.kind != "market" else self.mark
        if reference is not None:
            sl, tp = resolve_protection(request, request.side, reference, request.leverage, request.margin, request.margin * request.leverage / reference)
            self._validate_levels(request.side, reference, sl, tp)
        order = Order(uuid4().hex, request, now)
        self.orders.append(order)
        self.active_orders[order.id] = order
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
        order = next((o for o in self.pending_orders() if o.id == order_id), None)
        if order is None:
            raise ValueError("Pending order not found")
        order.status = "cancelled"
        self.active_orders.pop(order.id, None)

    def amend_order(self, order_id, price, now):
        order = self.active_orders.get(order_id)
        if order is None or order.request.kind == "market":
            raise ValueError("Pending limit/stop order required")
        if not price.is_finite() or price <= 0:
            raise ValueError("Invalid order price")
        r = OrderRequest.model_validate({**order.request.model_dump(), "price": price})
        sl, tp = resolve_protection(r, r.side, price, r.leverage, r.margin, r.margin * r.leverage / price)
        self._validate_levels(r.side, price, sl, tp)
        order.request = r
        order.created_at = now

    def request_close(self, now, position_id=None, fraction=D(1)):
        p = self.positions.get(position_id) if position_id else self.position
        if p is None or not D(0) < fraction <= D(1):
            raise ValueError("Invalid position or close fraction")
        if fraction < 1 and p.quantity * fraction < self.config.quantity_step:
            raise ValueError('Close quantity below quantity step')
        self.close_requests[p.order_id] = (now, fraction)

    def update_levels(self, position_id, sl, tp, sl_mode='price', tp_mode='price'):
        p = self.positions.get(position_id)
        if p is None:
            raise ValueError("Position not found")
        body = ProtectionLevels(stop_loss=sl, take_profit=tp, sl_mode=sl_mode, tp_mode=tp_mode)
        sl, tp = resolve_protection(body, p.side, p.entry, p.leverage, p.margin, p.quantity)
        self._validate_levels(p.side, self.mark if self.mark is not None else p.entry, sl, tp)
        p.stop_loss, p.take_profit = sl, tp

    def liquidation_price(self, p):
        direction = D(1) if p.side == "long" else D(-1)
        rate = self.config.maintenance_rate + self.config.fee_rate
        return max(D(0), (direction * p.entry - (p.margin - p.funding_paid) / p.quantity) / (direction - rate))

    def slipped(self, price, buy):
        return price * (1 + (1 if buy else -1) * self.config.slippage_bps / D(10000))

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
        if r.kind != 'limit':
            price = self.slipped(price, r.side == 'long')
        quantity = (r.margin * r.leverage / price / self.config.quantity_step).to_integral_value(rounding=ROUND_DOWN) * self.config.quantity_step
        notional = quantity * price
        if quantity < self.config.min_quantity or notional < self.config.min_notional or quantity <= 0:
            order.status, order.reason = 'rejected', 'Below configured minimum quantity/notional'
            return
        margin = notional / r.leverage
        try:
            sl, tp = resolve_protection(r, r.side, price, r.leverage, margin, quantity)
            self._validate_levels(r.side, price, sl, tp)
        except ValueError as exc:
            order.status, order.reason = "rejected", str(exc)
            return
        fee = notional * self.config.fee_rate
        if margin + fee > self.cash:
            order.status, order.reason = "rejected", "Insufficient balance"
            return
        self.cash -= margin + fee
        self.positions[order.id] = Position(r.side, price, quantity, margin, r.leverage,
                                 fee, now, sl, tp, order.id)
        order.status = "filled"

    def _close(self, p, price, now, reason, fraction=D(1)):
        if reason not in ("take_profit", "liquidation"):
            price = self.slipped(price, p.side == "short")
        qty = p.quantity if fraction == 1 else (p.quantity * fraction / self.config.quantity_step).to_integral_value(rounding=ROUND_DOWN) * self.config.quantity_step
        if qty <= 0:
            return
        fraction = qty / p.quantity
        margin, entry_fee, funding = p.margin * fraction, p.entry_fee * fraction, p.funding_paid * fraction
        gross = (price - p.entry) * qty * (1 if p.side == "long" else -1)
        fee = price * qty * self.config.fee_rate
        returned = D(0) if reason == "liquidation" else max(D(0), margin + gross - fee - funding)
        self.cash += returned
        self.trades.append({**asdict(p), "quantity": qty, "margin": margin, "entry_fee": entry_fee,
                            "funding_paid": funding, "exit": price, "closed_at": now,
                            "exit_fee": fee, "gross_pnl": gross,
                            "net_pnl": returned - margin - entry_fee, "reason": reason})
        self.close_requests.pop(p.order_id, None)
        if qty == p.quantity:
            del self.positions[p.order_id]
        else:
            p.quantity -= qty
            p.margin -= margin
            p.entry_fee -= entry_fee
            p.funding_paid -= funding

    def _protect(self, p, op, hi, lo, now, same_bar=False):
        sl, tp, liq = p.stop_loss, p.take_profit, self.liquidation_price(p)
        long = p.side == "long"
        adverse = lo if long else hi
        crossed = lambda level: adverse <= level if long else adverse >= level
        gap = lambda level: min(op, level) if long else max(op, level)
        # Liquidation at the open wins. Otherwise the nearer adverse level wins.
        if (op <= liq if long else op >= liq) and not same_bar:
            self._close(p, op, now, "liquidation")
        elif sl is not None and crossed(sl) and (sl > liq if long else sl < liq):
            self._close(p, sl if same_bar else gap(sl), now, "stop_loss")
        elif crossed(liq):
            self._close(p, liq if same_bar else gap(liq), now, "liquidation")
        elif sl is not None and crossed(sl):
            self._close(p, sl if same_bar else gap(sl), now, "stop_loss")
        elif not same_bar and tp is not None and (hi >= tp if long else lo <= tp):
            self._close(p, max(op, tp) if long else min(op, tp), now, "take_profit")

    def on_candle(self, candle: Candle):
        if candle.close_time <= self.last_time:
            return
        previous = self.last_time
        self.last_time = candle.close_time
        op, hi, lo, close = map(lambda x: D(str(x)), (candle.open, candle.high, candle.low, candle.close))
        if min(op, hi, lo, close) <= 0:
            return
        self.mark = close
        # Constant scenario funding at UTC 00/08/16; not exchange history.
        for p in list(self.positions.values()):
            boundaries = int(candle.close_time.timestamp()) // 28800 - int(max(previous, p.opened_at).timestamp()) // 28800
            if boundaries > 0:
                p.funding_paid += close * p.quantity * self.config.funding_rate * boundaries * (1 if p.side == "long" else -1)
            request = self.close_requests.get(p.order_id)
            if request and candle.open_time >= request[0]:
                self._close(p, op, candle.close_time, "manual", request[1])
            if p.order_id in self.positions:
                self._protect(p, op, hi, lo, candle.close_time)
        for order in self.pending_orders():
            if candle.open_time < order.created_at:
                continue
            price = self._fill_price(order, op, hi, lo)
            if price is not None:
                self._open(order, price, candle.close_time)
                self.active_orders.pop(order.id, None)
                p = self.positions.get(order.id)
                if p:
                    self._protect(p, op, hi, lo, candle.close_time, same_bar=True)

    def snapshot(self):
        positions = []
        unrealized = D(0)
        collateral = D(0)
        for p in self.positions.values():
            pnl = (self.mark - p.entry) * p.quantity * (1 if p.side == "long" else -1) if self.mark is not None else D(0)
            unrealized += pnl
            collateral += max(D(0), p.margin + pnl - p.funding_paid)
            positions.append({**asdict(p), "liquidation_price": self.liquidation_price(p), "unrealized_pnl": pnl,
                              "close_pending": p.order_id in self.close_requests})
        pending = self.pending_orders()
        reserved = self.reserved()
        return {"initial_balance": self.config.balance, "cash": self.cash,
                "available": self.cash - reserved, "reserved": reserved,
                "equity": self.cash + collateral, "config": self.config.model_dump(),
                "unrealized_pnl": unrealized, "mark": self.mark,
                "position": positions[0] if positions else None, "positions": positions,
                "pending": asdict(pending[0]) if pending else None,
                "pending_orders": [asdict(o) for o in pending],
                "orders": [asdict(o) for o in self.orders[-100:]],
                "trades": self.trades[-100:], "trade_count": len(self.trades),
                "realized_pnl": sum((t["net_pnl"] for t in self.trades), D(0)),
                "close_pending": bool(self.close_requests)}
