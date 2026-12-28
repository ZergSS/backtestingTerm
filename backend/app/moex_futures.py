"""Scenario MOEX futures model: fixed GO and tick value, no historical clearing."""
from dataclasses import asdict
from decimal import Decimal as D, ROUND_DOWN, ROUND_UP
from uuid import uuid4

from app.trading import TradingEngine, Order, OrderRequest, Position


class MoexFuturesEngine(TradingEngine):
    def __init__(self, config, now, mark=None):
        super().__init__(config, now, mark)
        if not config.contract_margin or not config.tick_value or not config.price_step:
            raise ValueError("Futures require GO, tick size and tick value")
        if config.historical_risk or config.use_risk_tiers or config.funding_rate or config.margin_mode != "isolated":
            raise ValueError("MOEX futures use scenario guarantee margin")
        self.multiplier = config.tick_value / config.price_step

    def quantity_for(self, r, price):
        return r.margin  # shared API field: number of contracts

    def required(self, r):
        return r.margin * self.config.contract_margin

    def reserved(self):
        # Include estimated entry fee at reference price.
        return sum((self.required(o.request) + o.request.margin *
                    (o.request.price or self.mark or D(0))*self.multiplier*self.reserve_rate()
                    for o in self.pending_orders()), D(0))

    def excursion_pnl_per_unit(self,p,price):
        return self.pnl(p,price,D(1))

    def pnl(self, p, price, qty=None):
        return (price-p.entry)*(p.quantity if qty is None else qty)*self.multiplier*(1 if p.side=="long" else -1)

    def equity_at(self, price):
        return self.cash + sum((p.margin+self.pnl(p,price) for p in self.positions.values()),D(0))

    def available(self):
        free=self.cash-self.reserved()
        if self.mark is not None:
            free=min(free,self.equity_at(self.mark)-sum((p.margin for p in self.positions.values()),D(0))-self.reserved())
        return max(D(0),free)

    def levels(self,r,price,qty):
        def level(value,mode,target):
            if value is None or mode=="price":
                return value
            direction=(1 if r.side=="long" else -1)*(1 if target else -1)
            distance=price*value/100 if mode=="price_pct" else (
                self.required(r)*value/100 if mode=="margin_pct" else value)/(qty*self.multiplier)
            return price+direction*distance
        return self.normalize_protection(r.side,level(r.stop_loss,r.sl_mode,False),level(r.take_profit,r.tp_mode,True))

    def validate_request(self,r,ref):
        if r.leverage!=1 or r.margin<1 or r.margin%1:
            raise ValueError("Enter a positive integer number of contracts; no leverage setting")
        self.check_price(r.price)
        if r.sl_mode=="price": self.check_price(r.stop_loss)
        if r.tp_mode=="price": self.check_price(r.take_profit)
        if ref is None or ref<=0:
            raise ValueError("No reference price")
        self.check_quantity(r.margin,ref,r.kind)
        self._validate_levels(r.side,ref,*self.levels(r,ref,r.margin))

    def submit(self,r,now):
        if len(self.positions)+len(self.active_orders)>=100 or len(self.orders)>=10000:
            raise ValueError("Order limit reached")
        ref=r.price or self.mark
        self.validate_request(r,ref)
        if self.required(r)+r.margin*ref*self.multiplier*self.reserve_rate()>self.available():
            raise ValueError("Insufficient guarantee margin")
        order=Order(uuid4().hex,r,now)
        self.orders.append(order)
        self.active_orders[order.id]=order
        return order

    def amend_order(self,order_id,price,now):
        order=self.active_orders.get(order_id)
        if order is None or order.request.kind=="market":
            raise ValueError("Pending limit/stop order required")
        r=OrderRequest.model_validate({**order.request.model_dump(),"price":price})
        self.validate_request(r,price)
        old=order.request
        order.request=r
        if self.reserved()>self.cash or (self.mark is not None and
            self.reserved()>self.equity_at(self.mark)-sum((p.margin for p in self.positions.values()),D(0))):
            order.request=old
            raise ValueError("Insufficient guarantee margin")
        order.created_at=now

    def update_levels(self,position_id,sl,tp,sl_mode="price",tp_mode="price"):
        p=self.positions.get(position_id)
        if p is None: raise ValueError("Position not found")
        r=OrderRequest(side=p.side,margin=p.quantity,stop_loss=sl,take_profit=tp,sl_mode=sl_mode,tp_mode=tp_mode)
        sl,tp=self.levels(r,p.entry,p.quantity)
        self._validate_levels(p.side,self.mark or p.entry,sl,tp)
        p.stop_loss,p.take_profit=sl,tp

    def _open(self,order,price,now,maker=False):
        r=order.request
        if r.kind!="limit": price=self.slipped(price,r.side=="long")
        try:
            self.check_price(price)
            self.check_quantity(r.margin,price,r.kind)
            sl,tp=self.levels(r,price,r.margin)
            self._validate_levels(r.side,price,sl,tp)
            margin=self.required(r)
            fee=price*r.margin*self.multiplier*self.fee(maker)
            own=margin+r.margin*(r.price or self.mark or price)*self.multiplier*self.reserve_rate()
            other=self.reserved()-own
            free=min(self.cash,self.equity_at(price)-sum((p.margin for p in self.positions.values()),D(0)))-other
            if margin+fee>free: raise ValueError("Insufficient guarantee margin")
        except ValueError as exc:
            order.status,order.reason="rejected",str(exc)
            return
        self.cash-=margin+fee
        self.positions[order.id]=Position(r.side,price,r.margin,margin,1,fee,now,sl,tp,order.id,entry_liquidity="maker" if maker else "taker")
        order.status="filled"

    def liquidation_price(self,p):
        # No exchange liquidation price can be inferred from fixed GO.
        return D(0) if p.side=="long" else D("Infinity")

    def breakeven(self,p):
        d=D(1) if p.side=="long" else D(-1)
        price=(d*p.entry+p.entry_fee/(p.quantity*self.multiplier))/(d-self.fee())
        return self.round_price(price/(1-d*self.config.slippage_bps/10000),ROUND_UP if d>0 else ROUND_DOWN)

    def _protect(self,p,op,hi,lo,now,same_bar=False,mark_bar=None):
        long=p.side=="long"
        sl,reason=p.stop_loss,"stop_loss"
        if p.trailing_stop is not None and (sl is None or (p.trailing_stop>sl if long else p.trailing_stop<sl)):
            sl,reason=p.trailing_stop,"trailing_stop"
        if sl is not None and (lo<=sl if long else hi>=sl):
            self._close(p,sl if same_bar else min(op,sl) if long else max(op,sl),now,reason)
        elif not same_bar and p.take_profit is not None and (hi>=p.take_profit if long else lo<=p.take_profit):
            self._close(p,max(op,p.take_profit) if long else min(op,p.take_profit),now,"take_profit")

    def _close(self,p,price,now,reason,fraction=D(1)):
        if reason!="take_profit": price=self.slipped(price,p.side=="short")
        qty=p.quantity if fraction==1 else (p.quantity*fraction).to_integral_value(rounding=ROUND_DOWN)
        if qty<=0: return
        fraction=qty/p.quantity
        margin,entry_fee=p.margin*fraction,p.entry_fee*fraction
        gross=self.pnl(p,price,qty)
        fee=price*qty*self.multiplier*self.fee(reason=="take_profit")
        self.cash+=margin+gross-fee
        self.update_excursion(p,price)
        self.trades.append({**asdict(p),"quantity":qty,"margin":margin,"entry_fee":entry_fee,
                            "mae":p.mae_per_unit*qty,"mfe":p.mfe_per_unit*qty,"exit":price,"closed_at":now,"exit_fee":fee,"gross_pnl":gross,
                            "net_pnl":gross-entry_fee-fee,"reason":reason})
        self.close_requests.pop(p.order_id,None)
        if qty==p.quantity: del self.positions[p.order_id]
        else:
            p.quantity-=qty
            p.margin-=margin
            p.entry_fee-=entry_fee

    def equity(self):
        total = sum((self.pnl(p, self.mark) for p in self.positions.values()), D(0)) if self.mark is not None else D(0)
        go = sum((p.margin for p in self.positions.values()), D(0))
        return self.cash + go + total

    def snapshot(self):
        state=super().snapshot()
        total=D(0)
        for row in state["positions"]:
            p=self.positions[row["order_id"]]
            pnl=self.pnl(p,self.mark) if self.mark is not None else D(0)
            total+=pnl
            row.update(unrealized_pnl=pnl,liquidation_price=None,maintenance_rate=None)
        go=sum((p.margin for p in self.positions.values()),D(0))
        state.update(contract_model="moex_futures",margin_mode="guarantee",
                     unrealized_pnl=total,equity=self.cash+go+total,
                     guarantee_margin=go,margin_shortfall=max(D(0),-self.cash-total),
                     variation_margin=total)
        return state
