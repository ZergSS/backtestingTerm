"""Read-only scenario preview using each supported trading engine."""
from decimal import Decimal as D
from typing import Literal

from pydantic import BaseModel, Field

from app.trading import TradingEngine, OrderRequest
from app.spot import SpotEngine
from app.inverse import InverseEngine
from app.moex_futures import MoexFuturesEngine
from copy import deepcopy


class RiskPreviewRequest(BaseModel):
    side: Literal["long", "short"]
    margin: D = Field(gt=0, le=1000000000)
    leverage: int = Field(ge=1, le=100)
    stop_pct: D = Field(gt=0, lt=100)
    target_pct: D = Field(gt=0, lt=100)
    risk_pct: D | None = Field(default=None, gt=0, le=100)


def preview(account, body, now):
    spot = isinstance(account, SpotEngine)
    inverse = isinstance(account, InverseEngine)
    futures = isinstance(account, MoexFuturesEngine)
    cross = type(account) is TradingEngine and account.config.margin_mode == "cross"
    if spot and body.side != "long":
        raise ValueError("Cash-market preview supports purchases only")
    if (spot or futures) and body.leverage != 1:
        raise ValueError("This market does not support leverage")
    if account.mark is None or account.mark <= 0:
        raise ValueError("No current replay price")
    if account.config.historical_risk:
        raise ValueError('Historical mark-price preview is not supported; use scenario risk mode')
    state = account.snapshot()
    available = account.available()
    equity = state["equity"]
    # A fresh engine uses the very same sizing, tick rounding, fee,
    # protection and liquidation methods without mutating the live account.
    def simulate(margin):
        model = deepcopy(account)
        # Existing positions and pending reserves are retained for Cross and GO checks.
        request = OrderRequest(side=body.side, margin=margin, leverage=body.leverage,
                               stop_loss=body.stop_pct, take_profit=body.target_pct,
                               sl_mode="price_pct", tp_mode="price_pct")
        order = model.submit(request, now)
        model._open(order, account.mark, now)
        if order.status != "filled":
            raise ValueError(order.reason)
        p = model.positions[order.id]
        liq = model.liquidation_price(p)
        if not (spot or futures or cross) and (p.stop_loss <= liq if p.side == "long" else p.stop_loss >= liq):
            raise ValueError("Stop loss lies at or beyond modeled liquidation")
        slipped_stop = model.slipped(p.stop_loss, p.side == 'short')
        if slipped_stop <= 0 or (not (spot or futures or cross) and (slipped_stop <= liq if p.side == 'long' else slipped_stop >= liq)):
            raise ValueError('Slipped stop reaches modeled liquidation')
        # Use the actual close path, including taker slippage and maker TP.
        model.active_orders.pop(order.id, None)
        if cross and any(model.cross_buffer(price)<=0 for price in (p.entry,slipped_stop,p.take_profit)):
            raise ValueError("Account-wide cross liquidation reached in scenario")
        stop, target = deepcopy(model), deepcopy(model)
        stop._close(stop.positions[order.id], p.stop_loss, now, "stop_loss")
        target._close(target.positions[order.id], p.take_profit, now, "take_profit")
        loss = -stop.trades[-1]["net_pnl"]
        profit = target.trades[-1]["net_pnl"]
        return dict(margin=margin, actual_margin=p.margin, quantity=p.quantity,
                    nominal=p.quantity if inverse else p.entry*p.quantity*(model.multiplier if futures else 1), entry=p.entry, entry_fee=p.entry_fee,
                    stop_loss=p.stop_loss, take_profit=p.take_profit,
                    liquidation_price=None if spot or futures or cross or not liq.is_finite() else liq or None, breakeven_price=model.breakeven(p),
                    loss=loss, profit=profit, risk_pct=loss/equity*100 if equity>0 else None,
                    reward_risk=profit/loss if loss>0 else None,
                    required=p.margin+p.entry_fee, available=available, equity=equity,
                    model="cross" if cross else "spot" if spot else "inverse" if inverse else "futures" if futures else "isolated",
                    order=request.model_dump())

    if body.risk_pct is None:
        return simulate(body.margin)
    if equity<=0 or available<=0:
        raise ValueError("No available risk capital")
    # Search over quote-margin budgets. Every returned candidate is verified
    # by the execution engine; tier boundaries can make feasibility nonmonotone.
    # This is a conservative feasible-size search, not a global optimizer.
    budget=equity*body.risk_pct/100
    step=account.config.quantity_step
    entry=account.slipped(account.mark,body.side=="long")
    cap=min(body.margin,available/(1+body.leverage*account.reserve_rate()))
    if futures:
        cap=min(body.margin,available/(account.config.contract_margin+entry*account.multiplier*account.reserve_rate()))
    factor=D(1) if futures else entry*body.leverage if inverse else D(body.leverage)/entry
    upper=int(cap*factor/step)
    if account.config.max_market_quantity is not None:
        upper=min(upper,int(account.config.max_market_quantity/step))
    elif account.config.max_quantity is not None:
        upper=min(upper,int(account.config.max_quantity/step))
    from decimal import ROUND_CEILING
    # Submission also validates quantity at the unslipped reference price.
    reference=account.mark
    minimum=account.config.min_quantity if futures else max(account.config.min_quantity,account.config.min_notional if inverse else account.config.min_notional/min(entry,reference))
    lower=max(1,int((minimum/step).to_integral_value(rounding=ROUND_CEILING)))
    best=None
    while lower<=upper:
        mid=(lower+upper)//2
        # Slight upward rounding protects against decimal division losing a step.
        margin=D(mid)*step if futures else min(cap,(D(mid)*step/factor).next_plus())
        if margin>cap:
            upper=mid-1
            continue
        try:
            result=simulate(margin)
        except ValueError:
            upper=mid-1
            continue
        if result["loss"]<=budget:
            best=result
            lower=mid+1
        else:
            upper=mid-1
    if best is None:
        raise ValueError("No valid order found within risk budget and margin cap")
    return best
