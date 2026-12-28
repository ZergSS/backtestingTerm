"""Inverse USD contracts, settled in the underlying coin."""
from dataclasses import asdict
from decimal import Decimal as D, ROUND_DOWN, ROUND_UP
from uuid import uuid4

from app.trading import TradingEngine, Order, OrderRequest, Position


class InverseEngine(TradingEngine):
    def __init__(self, config, now, mark=None):
        super().__init__(config, now, mark)
        if config.margin_mode != "isolated" or config.use_risk_tiers or config.historical_risk or config.funding_rate:
            raise ValueError("Inverse MVP supports isolated margin without funding or exchange risk tiers")

    def quantity_for(self, r, price):
        return (r.margin*r.leverage*price/self.config.quantity_step).to_integral_value(rounding=ROUND_DOWN)*self.config.quantity_step

    def check_quantity(self, quantity, price, kind):
        # Quantity is USD face value, not units of the underlying.
        super().check_quantity(quantity, D(1), kind)

    def levels(self, r, entry, margin, quantity):
        def level(value, mode, target):
            if value is None or mode == "price":
                return value
            direction = D(1) if r.side == "long" else D(-1)
            sign = direction if target else -direction
            if mode == "price_pct":
                price = entry*(1+sign*value/100)
            else:
                pnl = margin*value/100 if mode == "margin_pct" else value
                denominator = 1/entry-sign*pnl/quantity
                if denominator <= 0:
                    raise ValueError("Unreachable inverse protection target")
                price = 1/denominator
            if price <= 0:
                raise ValueError("Protection price must be positive")
            return price
        return self.normalize_protection(r.side,level(r.stop_loss,r.sl_mode,False),level(r.take_profit,r.tp_mode,True))

    def submit(self,r,now):
        if len(self.positions)+len(self.active_orders)>=100 or len(self.orders)>=10000:
            raise ValueError("Order limit reached")
        if r.leverage>self.config.max_leverage or (D(r.leverage)-1)%self.config.leverage_step:
            raise ValueError("Leverage outside instrument limits")
        self.check_risk(r.margin*r.leverage,r.leverage)
        if r.margin*(1+r.leverage*self.reserve_rate())>self.available():
            raise ValueError("Insufficient available balance")
        self.check_price(r.price)
        if r.sl_mode=="price": self.check_price(r.stop_loss)
        if r.tp_mode=="price": self.check_price(r.take_profit)
        ref = r.price or self.mark
        if ref is None or ref<=0:
            raise ValueError("No reference price")
        qty=self.quantity_for(r,ref)
        self.check_quantity(qty,ref,r.kind)
        self._validate_levels(r.side,ref,*self.levels(r,ref,qty/ref/r.leverage,qty))
        order=Order(uuid4().hex,r,now)
        self.orders.append(order)
        self.active_orders[order.id]=order
        return order

    def amend_order(self,order_id,price,now):
        order=self.active_orders.get(order_id)
        if order is None or order.request.kind=="market":
            raise ValueError("Pending limit/stop order required")
        self.check_price(price)
        r=OrderRequest.model_validate({**order.request.model_dump(),"price":price})
        q=self.quantity_for(r,price)
        self.check_quantity(q,price,r.kind)
        self._validate_levels(r.side,price,*self.levels(r,price,q/price/r.leverage,q))
        order.request,order.created_at=r,now

    def update_levels(self,position_id,sl,tp,sl_mode="price",tp_mode="price"):
        p=self.positions.get(position_id)
        if p is None:
            raise ValueError("Position not found")
        r=OrderRequest(side=p.side,margin=p.margin,leverage=p.leverage,stop_loss=sl,take_profit=tp,sl_mode=sl_mode,tp_mode=tp_mode)
        sl,tp=self.levels(r,p.entry,p.margin,p.quantity)
        self._validate_levels(p.side,self.mark or p.entry,sl,tp)
        p.stop_loss,p.take_profit=sl,tp

    def _open(self,order,price,now,maker=False):
        r=order.request
        if r.kind!="limit": price=self.slipped(price,r.side=="long")
        try:
            self.check_price(price)
            qty=self.quantity_for(r,price)
            self.check_quantity(qty,price,r.kind)
            notional=qty/price
            margin=notional/r.leverage
            self.check_risk(notional,r.leverage)
            sl,tp=self.levels(r,price,margin,qty)
            self._validate_levels(r.side,price,sl,tp)
            fee=notional*self.fee(maker)
            other=self.reserved()-r.margin*(1+r.leverage*self.reserve_rate())
            if margin+fee>self.cash-other:
                raise ValueError("Insufficient balance")
        except ValueError as exc:
            order.status,order.reason="rejected",str(exc)
            return
        self.cash-=margin+fee
        self.positions[order.id]=Position(r.side,price,qty,margin,r.leverage,fee,now,sl,tp,order.id,entry_liquidity="maker" if maker else "taker")
        order.status="filled"

    def excursion_pnl_per_unit(self,p,price):
        return self.pnl(p,price,D(1))

    def pnl(self,p,price,qty=None):
        return (p.quantity if qty is None else qty)*(1/p.entry-1/price)*(1 if p.side=="long" else -1)

    def liquidation_price(self,p):
        d=D(1) if p.side=="long" else D(-1)
        rate=self.config.maintenance_rate+self.fee()
        denominator=p.margin-p.funding_paid+d*p.quantity/p.entry
        if d<0 and denominator>=0:
            return D("Infinity")
        if d>0 and denominator<=0:
            # Unreachable in the supported zero-funding isolated model.
            raise ValueError("Invalid inverse collateral")
        return max(D(0),p.quantity*(d+rate)/denominator)

    def breakeven(self,p):
        d=D(1) if p.side=="long" else D(-1)
        denominator=d*p.quantity/p.entry-p.entry_fee-p.funding_paid
        if denominator==0:
            return None
        price=p.quantity*(d+self.fee())/denominator
        if price<=0:
            return None
        return self.round_price(price/(1-d*self.config.slippage_bps/10000),ROUND_UP if d>0 else ROUND_DOWN)

    def set_breakeven(self,position_id):
        p=self.positions.get(position_id)
        if p is None or self.breakeven(p) is None:
            raise ValueError("No finite breakeven price")
        self.update_levels(position_id,self.breakeven(p),p.take_profit)

    def _close(self,p,price,now,reason,fraction=D(1)):
        if reason not in ("take_profit","liquidation"):
            price=self.slipped(price,p.side=="short")
        qty=p.quantity if fraction==1 else (p.quantity*fraction/self.config.quantity_step).to_integral_value(rounding=ROUND_DOWN)*self.config.quantity_step
        if qty<=0: return
        fraction=qty/p.quantity
        margin,entry_fee=p.margin*fraction,p.entry_fee*fraction
        gross=self.pnl(p,price,qty)
        fee=qty/price*self.fee(reason=="take_profit")
        returned=D(0) if reason=="liquidation" else max(D(0),margin+gross-fee)
        self.cash+=returned
        self.update_excursion(p,price)
        self.trades.append({**asdict(p),"quantity":qty,"margin":margin,"entry_fee":entry_fee,
                            "mae":p.mae_per_unit*qty,"mfe":p.mfe_per_unit*qty,"exit":price,"closed_at":now,"exit_fee":fee,"gross_pnl":gross,
                            "net_pnl":returned-margin-entry_fee,"reason":reason})
        self.close_requests.pop(p.order_id,None)
        if qty==p.quantity:
            del self.positions[p.order_id]
        else:
            p.quantity-=qty
            p.margin-=margin
            p.entry_fee-=entry_fee

    def equity(self):
        collateral = D(0)
        for p in self.positions.values():
            pnl = self.pnl(p, self.mark) if self.mark else D(0)
            collateral += max(D(0), p.margin + pnl)
        return self.cash + collateral

    def snapshot(self):
        state=super().snapshot()
        total,collateral=D(0),D(0)
        for row in state["positions"]:
            p=self.positions[row["order_id"]]
            pnl=self.pnl(p,self.mark) if self.mark else D(0)
            total+=pnl
            collateral+=max(D(0),p.margin+pnl)
            row["unrealized_pnl"]=pnl
            if row["liquidation_price"] is not None and not row["liquidation_price"].is_finite():
                row["liquidation_price"]=None
        state.update(unrealized_pnl=total,equity=self.cash+collateral,
                     equity_usd=(self.cash+collateral)*self.mark if self.mark else None,
                     contract_model="inverse")
        return state
