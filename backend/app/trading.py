"""Single-instrument paper account. No exchange order submission."""
from dataclasses import dataclass, asdict
from datetime import datetime
from decimal import Decimal, ROUND_DOWN, ROUND_UP, ROUND_HALF_UP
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


class RiskTier(BaseModel):
    limit: Decimal = Field(gt=0)
    maintenance_rate: Decimal = Field(ge=0, lt=1)
    deduction: Decimal = Field(default=D(0), ge=0)
    max_leverage: Decimal = Field(ge=1)


class AccountConfig(BaseModel):
    contract_margin: Decimal | None = Field(default=None, gt=0)
    tick_value: Decimal | None = Field(default=None, gt=0)
    margin_mode: Literal['isolated', 'cross'] = 'isolated'
    use_risk_tiers: bool = False
    risk_tiers: list[RiskTier] = Field(default_factory=list)
    balance: Decimal = Field(default=D("1000"), gt=0, le=1000000000)
    fee_rate: Decimal = Field(default=D("0.00055"), ge=0, le=D("0.01"))
    maker_fee: Decimal | None = Field(default=None, ge=0, le=D("0.01"))
    taker_fee: Decimal | None = Field(default=None, ge=0, le=D("0.01"))
    price_step: Decimal | None = Field(default=None, gt=0)
    min_price: Decimal | None = Field(default=None, gt=0)
    max_price: Decimal | None = Field(default=None, gt=0)
    max_quantity: Decimal | None = Field(default=None, gt=0)
    max_market_quantity: Decimal | None = Field(default=None, gt=0)
    max_leverage: Decimal = Field(default=D(100), ge=1)
    leverage_step: Decimal = Field(default=D(1), gt=0)
    maintenance_rate: Decimal = Field(default=D("0.005"), ge=0, le=D("0.1"))
    slippage_bps: Decimal = Field(default=D("0"), ge=0, le=100)
    quantity_step: Decimal = Field(default=D("0.001"), gt=0)
    min_quantity: Decimal = Field(default=D("0.001"), gt=0)
    min_notional: Decimal = Field(default=D("0"), ge=0)
    historical_risk: bool = False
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
    entry_liquidity: str = 'taker'
    trailing_pct: Decimal | None = None
    trailing_anchor: Decimal | None = None
    trailing_stop: Decimal | None = None
    mae_per_unit: Decimal = D(0)
    mfe_per_unit: Decimal = D(0)


class TradingEngine:
    """Multiple independent isolated lots and pending entry orders."""

    def __init__(self, config: AccountConfig, now: datetime, mark: Decimal | None = None):
        self.config = config
        self.order_id_factory = lambda: uuid4().hex
        self.cash = config.balance
        self.mark = mark
        self.mark_price = None
        self.risk_marks = {}
        self.risk_funding = {}
        self.positions: dict[str, Position] = {}
        self.orders: list[Order] = []
        self.active_orders: dict[str, Order] = {}
        self.trades: list[dict] = []
        self.last_time = now
        self.close_requests: dict[str, tuple[datetime, Decimal]] = {}
        self.protection_changes: dict[str, list[tuple[datetime, Decimal | None, Decimal | None]]] = {}

    @property
    def position(self):
        return next(iter(self.positions.values()), None)

    def pending_orders(self):
        return list(self.active_orders.values())

    def fee(self, maker=False):
        value = self.config.maker_fee if maker else self.config.taker_fee
        return self.config.fee_rate if value is None else value

    def reserve_rate(self):
        return max(self.fee(), self.fee(True))

    def round_price(self, price, rounding=ROUND_HALF_UP):
        if price is None or self.config.price_step is None:
            return price
        step = self.config.price_step
        return (price / step).to_integral_value(rounding=rounding) * step

    def check_price(self, price):
        if price is None:
            return
        if price <= 0 or (self.config.min_price is not None and price < self.config.min_price) or (self.config.max_price is not None and price > self.config.max_price):
            raise ValueError('Price outside instrument limits')
        if self.config.price_step is not None and price % self.config.price_step:
            raise ValueError(f'Price {price} does not match instrument tick size {self.config.price_step}; nearest valid price: {self.round_price(price)}')

    def normalize_protection(self, side, sl, tp):
        # Round toward entry: do not increase intended risk or reward distance.
        sl = self.round_price(sl, ROUND_UP if side=='long' else ROUND_DOWN)
        tp = self.round_price(tp, ROUND_DOWN if side=='long' else ROUND_UP)
        self.check_price(sl)
        self.check_price(tp)
        return sl,tp

    def tier(self, notional):
        if not self.config.use_risk_tiers:
            return RiskTier(limit=D("1e30"), maintenance_rate=self.config.maintenance_rate,
                            max_leverage=self.config.max_leverage)
        for tier in sorted(self.config.risk_tiers, key=lambda x:x.limit):
            if notional <= tier.limit:
                return tier
        raise ValueError("Position exceeds configured risk tiers")

    def check_risk(self, notional, leverage):
        tier = self.tier(notional)
        if leverage > tier.max_leverage or D(1)/leverage <= tier.maintenance_rate+self.fee():
            raise ValueError("Leverage too high for position risk tier")
        return tier

    def cross_equity(self, price):
        return self.cash + sum((p.margin - p.funding_paid +
            (price-p.entry)*p.quantity*(1 if p.side=='long' else -1)
            for p in self.positions.values()), D(0))

    def cross_maintenance(self, price):
        return sum((max(D(0), price*p.quantity*self.tier(p.entry*p.quantity).maintenance_rate
                         - self.tier(p.entry*p.quantity).deduction)
                    + price*p.quantity*self.fee() for p in self.positions.values()), D(0))

    def cross_buffer(self, price):
        return self.cross_equity(price)-self.cross_maintenance(price)

    def available(self):
        free = self.cash-self.reserved()
        if self.config.margin_mode == 'cross' and self.positions:
            price = self.mark_price if self.mark_price is not None else self.mark
            if price is not None:
                initial = sum((p.margin for p in self.positions.values()), D(0))
                free = min(free, self.cross_equity(price)-initial-self.reserved())
        return max(D(0), free)

    def cross_liquidate(self, op, hi, lo, now):
        if self.config.margin_mode != 'cross' or not self.positions:
            return False
        # The buffer is concave in price with fixed entry tiers. A breach
        # inside a bar therefore implies a breach at an endpoint.
        if self.cross_buffer(op) <= 0:
            price = op
        else:
            breached = [x for x in (lo,hi) if self.cross_buffer(x)<=0]
            if not breached:
                return False
            roots = []
            for extreme in breached:
                safe, bad = op, extreme
                for _ in range(64):
                    mid = (safe+bad)/2
                    if self.cross_buffer(mid)>0:
                        safe=mid
                    else:
                        bad=mid
                roots.append(bad)
            price = min(roots,key=lambda x:abs(x-op))
        for order in self.pending_orders():
            order.status,order.reason='cancelled','Cross liquidation'
        self.active_orders.clear()
        for p in list(self.positions.values()):
            self._close(p,price,now,'cross_liquidation')
        # Limited-liability paper account: record any gap deficit explicitly.
        self.settle_deficit()
        return True

    def settle_deficit(self):
        if not self.positions and self.cash < 0:
            deficit = -self.cash
            self.trades[-1]['bankruptcy_adjustment'] = deficit
            self.trades[-1]['net_pnl'] += deficit
            self.cash = D(0)

    def reserved(self):
        return sum((o.request.margin * (1 + o.request.leverage * self.reserve_rate()) for o in self.pending_orders()), D(0))

    def pending(self):
        return next(iter(self.active_orders.values()), None)

    def new_order_id(self):
        return self.order_id_factory()

    def submit(self, request: OrderRequest, now: datetime):
        if len(self.positions) + len(self.pending_orders()) >= 100:
            raise ValueError("Maximum 100 active lots and orders")
        if request.leverage > self.config.max_leverage or (D(request.leverage)-1) % self.config.leverage_step:
            raise ValueError('Leverage outside instrument limits')
        self.check_price(request.price)
        if request.sl_mode == 'price': self.check_price(request.stop_loss)
        if request.tp_mode == 'price': self.check_price(request.take_profit)
        self.check_risk(request.margin*request.leverage, request.leverage)
        if len(self.orders) >= 10000:
            raise ValueError("Order history limit reached")
        required = request.margin * (1 + request.leverage * self.reserve_rate())
        if required > self.available():
            raise ValueError("Insufficient available balance")
        reference = request.price if request.kind != "market" else self.mark
        if reference is not None and reference > 0:
            self.check_quantity(self.quantity_for(request, reference), reference, request.kind)
            sl, tp = resolve_protection(request, request.side, reference, request.leverage, request.margin, request.margin * request.leverage / reference)
            self._validate_levels(request.side, reference, sl, tp)
        order = Order(self.new_order_id(), request, now)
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

    def quantity_for(self, r, price):
        return (r.margin * r.leverage / price / self.config.quantity_step).to_integral_value(rounding=ROUND_DOWN) * self.config.quantity_step

    def check_quantity(self, quantity, price, kind):
        maximum = self.config.max_market_quantity if kind in ('market','stop') and self.config.max_market_quantity is not None else self.config.max_quantity
        if quantity <= 0 or quantity < self.config.min_quantity or quantity * price < self.config.min_notional:
            raise ValueError('Below instrument minimum quantity/notional')
        if maximum is not None and quantity > maximum:
            raise ValueError('Above instrument maximum quantity')

    def amend_order(self, order_id, price, now):
        order = self.active_orders.get(order_id)
        if order is None or order.request.kind == "market":
            raise ValueError("Pending limit/stop order required")
        if not price.is_finite() or price <= 0:
            raise ValueError("Invalid order price")
        self.check_price(price)
        r = OrderRequest.model_validate({**order.request.model_dump(), "price": price})
        self.check_quantity(self.quantity_for(r, price), price, r.kind)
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
        sl,tp = self.normalize_protection(p.side, sl,tp)
        self._validate_levels(p.side, self.mark if self.mark is not None else p.entry, sl, tp)
        p.stop_loss, p.take_profit = sl, tp

    def schedule_protection(self, position_id, sl, tp, sl_mode, tp_mode, now):
        """Validate using the market-specific model, activate only on eligible bars."""
        p = self.positions.get(position_id)
        if p is None:
            raise ValueError("Position not found")
        old = p.stop_loss, p.take_profit
        self.update_levels(position_id, sl, tp, sl_mode, tp_mode)
        if now <= self.last_time:
            self.protection_changes.pop(position_id, None)
            return
        new = p.stop_loss, p.take_profit
        p.stop_loss, p.take_profit = old
        # Latest requested levels supersede earlier unexecuted changes.
        self.protection_changes[position_id] = [(now, *new)]

    def activate_protection(self, open_time):
        for pid, changes in list(self.protection_changes.items()):
            p = self.positions.get(pid)
            if p is None:
                del self.protection_changes[pid]
                continue
            if changes[-1][0] <= open_time:
                _, p.stop_loss, p.take_profit = changes[-1]
                del self.protection_changes[pid]

    def liquidation_price(self, p):
        direction = D(1) if p.side == "long" else D(-1)
        # Isolated-lot tier fixed by entry notional, not account-wide exposure.
        tier = self.tier(p.entry*p.quantity)
        rate = tier.maintenance_rate + self.fee()
        return max(D(0), (direction*p.entry - (p.margin-p.funding_paid+tier.deduction)/p.quantity)/(direction-rate))

    def set_trailing(self, position_id, percent):
        p = self.positions.get(position_id)
        if p is None:
            raise ValueError("Position not found")
        if percent is not None and (not percent.is_finite() or not D(0)<percent<D(100)):
            raise ValueError("Trailing distance must be between 0 and 100 percent")
        p.trailing_pct = percent
        p.trailing_anchor = (self.mark or p.entry) if percent is not None else None
        p.trailing_stop = None
        if percent is not None:
            self.advance_trailing(p, p.trailing_anchor)

    def advance_trailing(self, p, close):
        if p.trailing_pct is None:
            return
        long = p.side == "long"
        p.trailing_anchor = max(p.trailing_anchor,close) if long else min(p.trailing_anchor,close)
        candidate = self.round_price(p.trailing_anchor*(1+(-1 if long else 1)*p.trailing_pct/D(100)),
                                     ROUND_DOWN if long else ROUND_UP)
        if candidate > 0:
            p.trailing_stop = candidate

    def breakeven(self, p):
        direction = D(1) if p.side == "long" else D(-1)
        # Gross PnL minus actual entry fee, accumulated funding and taker exit fee.
        exit_price = (direction*p.entry + (p.entry_fee+p.funding_paid)/p.quantity)/(direction-self.fee())
        trigger = exit_price / (1-direction*self.config.slippage_bps/D(10000))
        return self.round_price(trigger, ROUND_UP if direction > 0 else ROUND_DOWN)

    def set_breakeven(self, position_id):
        p = self.positions.get(position_id)
        if p is None:
            raise ValueError('Position not found')
        self.update_levels(position_id, self.breakeven(p), p.take_profit)

    def slipped(self, price, buy):
        return self.round_price(price * (1 + (1 if buy else -1) * self.config.slippage_bps / D(10000)), ROUND_UP if buy else ROUND_DOWN)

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

    def _open(self, order, price, now, maker=False):
        r = order.request
        if r.kind != 'limit':
            price = self.slipped(price, r.side == 'long')
        try:
            self.check_price(price)
            quantity = self.quantity_for(r, price)
            self.check_quantity(quantity, price, r.kind)
            self.check_risk(quantity*price, r.leverage)
        except ValueError as exc:
            order.status, order.reason = 'rejected', str(exc)
            return
        notional = quantity * price
        margin = notional / r.leverage
        try:
            sl, tp = resolve_protection(r, r.side, price, r.leverage, margin, quantity)
            sl,tp = self.normalize_protection(r.side,sl,tp)
            self._validate_levels(r.side, price, sl, tp)
        except ValueError as exc:
            order.status, order.reason = "rejected", str(exc)
            return
        fee = notional * self.fee(maker)
        other_reserve = self.reserved() - r.margin*(1+r.leverage*self.reserve_rate())
        free = self.cash - other_reserve
        if self.config.margin_mode == 'cross':
            initial = sum((p.margin for p in self.positions.values()), D(0))
            free = min(free, self.cross_equity(price)-initial-other_reserve)
        if margin + fee > free:
            order.status, order.reason = "rejected", "Insufficient balance"
            return
        self.cash -= margin + fee
        self.positions[order.id] = Position(r.side, price, quantity, margin, r.leverage,
                                 fee, now, sl, tp, order.id, entry_liquidity='maker' if maker else 'taker')
        order.status = "filled"

    def _close(self, p, price, now, reason, fraction=D(1)):
        if reason not in ("take_profit", "liquidation", "cross_liquidation"):
            price = self.slipped(price, p.side == "short")
        qty = p.quantity if fraction == 1 else (p.quantity * fraction / self.config.quantity_step).to_integral_value(rounding=ROUND_DOWN) * self.config.quantity_step
        if qty <= 0:
            return
        fraction = qty / p.quantity
        margin, entry_fee, funding = p.margin * fraction, p.entry_fee * fraction, p.funding_paid * fraction
        gross = (price - p.entry) * qty * (1 if p.side == "long" else -1)
        fee = price * qty * self.fee(reason == 'take_profit')
        returned = margin + gross - fee - funding
        if self.config.margin_mode == 'isolated':
            returned = D(0) if reason == "liquidation" else max(D(0), returned)
        self.cash += returned
        self.update_excursion(p, price)
        self.trades.append({**asdict(p), "quantity": qty, "margin": margin, "entry_fee": entry_fee,
                            "funding_paid": funding, "mae": p.mae_per_unit*qty, "mfe": p.mfe_per_unit*qty, "exit": price, "closed_at": now,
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

    def _protect(self, p, op, hi, lo, now, same_bar=False, mark_bar=None):
        sl, tp, liq = p.stop_loss, p.take_profit, self.liquidation_price(p)
        long = p.side == "long"
        trailing = p.trailing_stop
        reason = 'stop_loss'
        if trailing is not None and (sl is None or (trailing > sl if long else trailing < sl)):
            sl, reason = trailing, 'trailing_stop'
        adverse = lo if long else hi
        crossed = lambda level: adverse <= level if long else adverse >= level
        gap = lambda level: min(op, level) if long else max(op, level)
        if self.config.margin_mode == 'cross':
            if sl is not None and crossed(sl):
                self._close(p, sl if same_bar else gap(sl), now, reason)
            elif not same_bar and tp is not None and (hi >= tp if long else lo <= tp):
                self._close(p,max(op,tp) if long else min(op,tp),now,'take_profit')
            return
        if self.config.historical_risk:
            # OHLC cannot resolve ordering across trade and mark streams.
            # Conservative priority: liquidation before trade-based protection.
            if mark_bar is not None:
                mo,mh,ml,mc = mark_bar
                if (ml <= liq if long else mh >= liq):
                    self._close(p, min(mo,liq) if long else max(mo,liq), now, "liquidation")
                    return
            if sl is not None and crossed(sl):
                self._close(p, sl if same_bar else gap(sl), now, reason)
            elif not same_bar and tp is not None and (hi >= tp if long else lo <= tp):
                self._close(p, max(op,tp) if long else min(op,tp), now, "take_profit")
            return
        # Liquidation at the open wins. Otherwise the nearer adverse level wins.
        if (op <= liq if long else op >= liq) and not same_bar:
            self._close(p, op, now, "liquidation")
        elif sl is not None and crossed(sl) and (sl > liq if long else sl < liq):
            self._close(p, sl if same_bar else gap(sl), now, reason)
        elif crossed(liq):
            self._close(p, liq if same_bar else gap(liq), now, "liquidation")
        elif sl is not None and crossed(sl):
            self._close(p, sl if same_bar else gap(sl), now, reason)
        elif not same_bar and tp is not None and (hi >= tp if long else lo <= tp):
            self._close(p, max(op, tp) if long else min(op, tp), now, "take_profit")

    def excursion_pnl_per_unit(self, p, price):
        return (price-p.entry)*(1 if p.side=="long" else -1)

    def update_excursion(self, p, *prices):
        for price in prices:
            pnl=self.excursion_pnl_per_unit(p,price)
            p.mae_per_unit=max(p.mae_per_unit,-pnl)
            p.mfe_per_unit=max(p.mfe_per_unit,pnl)

    def on_candle(self, candle: Candle):
        if candle.close_time <= self.last_time:
            return
        previous = self.last_time
        if self.config.historical_risk and candle.close_time not in self.risk_marks:
            raise ValueError('Missing historical Mark Price for trading candle')
        self.last_time = candle.close_time
        op, hi, lo, close = map(lambda x: D(str(x)), (candle.open, candle.high, candle.low, candle.close))
        if min(op, hi, lo, close) <= 0:
            self.last_time = previous
            raise ValueError('Nonpositive trading price')
        self.activate_protection(candle.open_time)
        self.mark = close
        mark_bar = None
        if self.config.historical_risk:
            mark_bar = self.risk_marks.get(candle.close_time)
            if mark_bar is not None:
                self.mark_price = mark_bar[3]
        risk_op,risk_hi,risk_lo = mark_bar[:3] if mark_bar is not None else (op,hi,lo)
        # Constant scenario funding at UTC 00/08/16; not exchange history.
        for p in list(self.positions.values()):
            boundaries = int(candle.close_time.timestamp()) // 28800 - int(max(previous, p.opened_at).timestamp()) // 28800
            if self.config.historical_risk:
                for timestamp, rate in self.risk_funding.items():
                    if max(previous,p.opened_at) < timestamp <= candle.close_time:
                        funding_mark = self.risk_marks[timestamp][3]
                        p.funding_paid += funding_mark*p.quantity*rate*(1 if p.side=="long" else -1)
            elif boundaries > 0:
                p.funding_paid += close * p.quantity * self.config.funding_rate * boundaries * (1 if p.side == "long" else -1)
        for p in self.positions.values():
            self.update_excursion(p, op)
        if self.cross_liquidate(risk_op,risk_hi,risk_lo,candle.close_time):
            return
        for p in list(self.positions.values()):
            request = self.close_requests.get(p.order_id)
            # At the opening price, a liquidation already triggered cannot be avoided by a manual close.
            risk_open = mark_bar[0] if mark_bar is not None else op
            liq = self.liquidation_price(p)
            if self.config.margin_mode == 'isolated' and (risk_open <= liq if p.side == 'long' else risk_open >= liq):
                self._close(p, risk_open, candle.close_time, 'liquidation')
                continue
            if request and candle.open_time >= request[0]:
                self._close(p, op, candle.close_time, "manual", request[1])
            if p.order_id in self.positions:
                self._protect(p, op, hi, lo, candle.close_time, mark_bar=mark_bar)
                if p.order_id in self.positions:
                    self.update_excursion(p, hi, lo)
                    self.advance_trailing(p, close)
        if self.config.margin_mode == 'cross':
            self.settle_deficit()
            if self.cross_liquidate(risk_op,risk_hi,risk_lo,candle.close_time):
                return
        for order in self.pending_orders():
            if order.id not in self.active_orders:
                continue
            if candle.open_time < order.created_at:
                continue
            price = self._fill_price(order, op, hi, lo)
            if price is not None:
                maker = order.request.kind == 'limit' and (op > order.request.price if order.request.side == 'long' else op < order.request.price)
                self._open(order, price, candle.close_time, maker)
                self.active_orders.pop(order.id, None)
                p = self.positions.get(order.id)
                if p:
                    if self.cross_liquidate(risk_op,risk_hi,risk_lo,candle.close_time):
                        return
                    self._protect(p, op, hi, lo, candle.close_time, same_bar=True, mark_bar=mark_bar)
                    if self.config.margin_mode == 'cross':
                        self.settle_deficit()

    def _valuation(self, p):
        valuation = self.mark_price if self.config.historical_risk and self.mark_price is not None else self.mark
        pnl = (valuation - p.entry) * p.quantity * (1 if p.side == "long" else -1) if valuation is not None else D(0)
        value = p.margin + pnl - p.funding_paid
        return pnl, value if self.config.margin_mode == "cross" else max(D(0), value)

    def equity(self):
        """Mark-to-market equity without serializing orders or trade history."""
        return self.cash + sum((self._valuation(p)[1] for p in self.positions.values()), D(0))

    def snapshot(self):
        positions = []
        unrealized = D(0)
        collateral = D(0)
        for p in self.positions.values():
            pnl, value = self._valuation(p)
            unrealized += pnl
            collateral += value
            positions.append({**asdict(p), "liquidation_price": self.liquidation_price(p) if self.config.margin_mode=="isolated" else None, "breakeven_price": self.breakeven(p), "maintenance_rate": self.tier(p.entry*p.quantity).maintenance_rate, "unrealized_pnl": pnl,
                              "close_pending": p.order_id in self.close_requests})
        pending = self.pending_orders()
        reserved = self.reserved()
        return {"initial_balance": self.config.balance, "cash": self.cash,
                "available": self.available(), "reserved": reserved,
                "margin_mode": self.config.margin_mode,
                "maintenance_margin": self.cross_maintenance(self.mark_price or self.mark) if self.config.margin_mode=="cross" and (self.mark_price or self.mark) else None,
                "equity": self.cash + collateral, "config": self.config.model_dump(),
                "unrealized_pnl": unrealized, "mark": self.mark, "mark_price": self.mark_price,
                "position": positions[0] if positions else None, "positions": positions,
                "pending": asdict(pending[0]) if pending else None,
                "pending_orders": [asdict(o) for o in pending],
                "orders": [asdict(o) for o in self.orders[-100:]],
                "trades": self.trades[-100:], "trade_count": len(self.trades),
                "realized_pnl": sum((t["net_pnl"] for t in self.trades), D(0)),
                "close_pending": bool(self.close_requests)}
