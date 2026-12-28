"""Spot inventory lots; fees are modeled in quote currency."""
from dataclasses import asdict
from decimal import Decimal as D, ROUND_DOWN

from app.trading import TradingEngine, Order, OrderRequest


class SpotEngine(TradingEngine):
    """Cash purchases and sales of owned units, with FIFO discretionary sales."""

    def __init__(self, config, now, mark=None):
        super().__init__(config, now, mark)
        if config.historical_risk or config.use_risk_tiers or config.margin_mode != "isolated" or config.funding_rate:
            raise ValueError("Spot does not support derivatives risk settings")
        self.sell_allocations = {}

    def reserved(self):
        return sum((o.request.margin*(1+self.reserve_rate()) for o in self.pending_orders()
                    if o.request.side == "long"), D(0))

    def reserved_units(self, position_id=None):
        return sum((q for allocations in self.sell_allocations.values() for pid,q in allocations
                    if position_id is None or pid == position_id), D(0))

    def units(self):
        return sum((p.quantity for p in self.positions.values()), D(0))

    def submit(self, request, now):
        if request.leverage != 1:
            raise ValueError("Spot leverage must equal one")
        if request.side == "long":
            return super().submit(request, now)
        if request.stop_loss is not None or request.take_profit is not None:
            raise ValueError("Sell orders do not open a short or attach protection")
        # For a spot sell, the shared request margin field means base quantity.
        qty = request.margin
        if qty % self.config.quantity_step:
            raise ValueError("Sell quantity does not match quantity step")
        self.check_price(request.price)
        ref = request.price or self.mark
        if ref is None:
            raise ValueError("No reference price")
        self.check_quantity(qty, ref, request.kind)
        if len(self.orders) >= 10000 or len(self.active_orders)+len(self.positions)>=100:
            raise ValueError("Order limit reached")
        remaining, allocations = qty, []
        for p in self.positions.values():
            if p.order_id in self.close_requests:
                continue
            free = p.quantity-self.reserved_units(p.order_id)
            take = min(remaining,free)
            if take > 0:
                allocations.append((p.order_id,take))
                remaining -= take
            if remaining == 0:
                break
        if remaining:
            raise ValueError("Insufficient unreserved base asset")
        from uuid import uuid4
        order = Order(uuid4().hex,request,now)
        self.orders.append(order)
        self.active_orders[order.id] = order
        self.sell_allocations[order.id] = allocations
        return order

    def cancel(self, order_id):
        super().cancel(order_id)
        self.sell_allocations.pop(order_id,None)

    def amend_order(self, order_id, price, now):
        order = self.active_orders.get(order_id)
        if order is not None and order.request.side == "short":
            if order.request.kind == "market":
                raise ValueError("Pending limit/stop order required")
            self.check_price(price)
            self.check_price(price)
            self.check_quantity(order.request.margin,price,order.request.kind)
            order.request = OrderRequest.model_validate({**order.request.model_dump(),"price":price})
            order.created_at = now
            return
        super().amend_order(order_id,price,now)

    def request_close(self, now, position_id=None, fraction=D(1)):
        p = self.positions.get(position_id) if position_id else self.position
        if p is None or self.reserved_units(p.order_id)>0:
            raise ValueError("Cancel reserved sell orders before closing this lot")
        super().request_close(now,position_id,fraction)

    def _open(self, order, price, now, maker=False):
        if order.request.side == "long":
            # Parent's purchase accounting debits full notional and quote fee.
            super()._open(order,price,now,maker)
            return
        if order.request.kind != "limit":
            price = self.slipped(price,False)
        allocations = self.sell_allocations.pop(order.id,[])
        try:
            self.check_quantity(order.request.margin,price,order.request.kind)
        except ValueError as exc:
            order.status,order.reason="rejected",str(exc)
            return
        if not allocations or any(pid not in self.positions or self.positions[pid].quantity<q for pid,q in allocations):
            order.status,order.reason="rejected","Reserved inventory unavailable"
            return
        for pid,q in allocations:
            p = self.positions[pid]
            self._sell(p,price,now,"sell",q,maker)
        order.status="filled"

    def _sell(self,p,price,now,reason,qty,maker=False):
        portion = qty/p.quantity
        cost, entry_fee = p.margin*portion,p.entry_fee*portion
        fee = price*qty*self.fee(maker)
        proceeds = price*qty-fee
        self.cash += proceeds
        self.update_excursion(p,price)
        self.trades.append({**asdict(p),"quantity":qty,"margin":cost,"entry_fee":entry_fee,
                            "mae":p.mae_per_unit*qty,"mfe":p.mfe_per_unit*qty,"exit":price,"closed_at":now,"exit_fee":fee,"gross_pnl":price*qty-cost,
                            "net_pnl":proceeds-cost-entry_fee,"reason":reason})
        self.close_requests.pop(p.order_id,None)
        if qty == p.quantity:
            del self.positions[p.order_id]
        else:
            p.quantity -= qty
            p.margin -= cost
            p.entry_fee -= entry_fee

    def _close(self,p,price,now,reason,fraction=D(1)):
        # Automatic protection cancels competing sell reservations first.
        for oid,allocations in list(self.sell_allocations.items()):
            if any(pid==p.order_id for pid,_ in allocations):
                self.cancel(oid)
        qty = p.quantity if fraction==1 else (p.quantity*fraction/self.config.quantity_step).to_integral_value(rounding=ROUND_DOWN)*self.config.quantity_step
        if qty<=0:
            return
        maker = reason=="take_profit"
        self._sell(p,price if maker else self.slipped(price,False),now,reason,qty,maker)

    def _protect(self,p,op,hi,lo,now,same_bar=False,mark_bar=None):
        sl = p.stop_loss
        reason = 'stop_loss'
        if p.trailing_stop is not None and (sl is None or p.trailing_stop > sl):
            sl,reason = p.trailing_stop,'trailing_stop'
        if sl is not None and lo <= sl:
            self._close(p,sl if same_bar else min(op,sl),now,reason)
        elif not same_bar and p.take_profit is not None and hi >= p.take_profit:
            self._close(p,max(op,p.take_profit),now,'take_profit')

    def liquidation_price(self,p):
        return D(0)

    def check_risk(self,notional,leverage):
        if leverage != 1:
            raise ValueError("Spot has no leverage")

    def equity(self):
        return self.cash + self.units() * (self.mark or D(0))

    def snapshot(self):
        state=super().snapshot()
        units=self.units()
        for p in state["positions"]:
            p["liquidation_price"]=None
            p["maintenance_rate"]=None
        state.update(margin_mode="spot",base_balance=units,
                     base_available=units-self.reserved_units()-sum((p.quantity for p in self.positions.values() if p.order_id in self.close_requests),D(0)),base_reserved=self.reserved_units(),
                     average_entry=sum((p.margin for p in self.positions.values()),D(0))/units if units else None,
                     equity=self.cash+units*(self.mark or D(0)))
        return state
