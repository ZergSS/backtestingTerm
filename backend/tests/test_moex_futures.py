from datetime import UTC, datetime, timedelta
from decimal import Decimal as D

import pytest

from app.models.market import Candle
from app.moex_futures import MoexFuturesEngine
from app.trading import AccountConfig, OrderRequest

START = datetime(2024, 1, 1, tzinfo=UTC)
MINUTE = timedelta(minutes=1)


def bar(i, price):
    return Candle(open_time=START+i*MINUTE, close_time=START+(i+1)*MINUTE,
                  open=price, high=price, low=price, close=price, volume=100)


def account():
    return MoexFuturesEngine(AccountConfig(balance=D(100000), contract_margin=D(15000),
        price_step=D(10), tick_value=D(20), quantity_step=D(1), min_quantity=D(1),
        max_leverage=D(1), fee_rate=D(0)), START, D(100000))


@pytest.mark.parametrize("side,exit_price", [("long", 101000), ("short", 99000)])
def test_tick_pnl_and_guarantee(side, exit_price):
    a=account()
    o=a.submit(OrderRequest(side=side,margin=D(3)),START)
    assert a.reserved()==D(45000)
    a.on_candle(bar(0,100000))
    assert a.cash==D(55000)
    a.request_close(START+MINUTE,o.id)
    a.on_candle(bar(1,exit_price))
    assert a.cash==D(106000)
    assert a.trades[-1]["net_pnl"]==D(6000)


def test_contract_constraints():
    a=account()
    for qty in ("0.5","1.5"):
        with pytest.raises(ValueError,match="integer"):
            a.submit(OrderRequest(side="long",margin=D(qty)),START)
    with pytest.raises(ValueError,match="guarantee"):
        a.submit(OrderRequest(side="long",margin=D(7)),START)


def test_partial_close():
    a=account()
    o=a.submit(OrderRequest(side="long",margin=D(4)),START)
    a.on_candle(bar(0,100000))
    a.request_close(START+MINUTE,o.id,D(".5"))
    a.on_candle(bar(1,101000))
    assert a.position.quantity==D(2)
    assert a.position.margin==D(30000)
    assert a.snapshot()["equity"]==D(108000)


def test_loss_not_capped_at_guarantee():
    a=account()
    o=a.submit(OrderRequest(side="long",margin=D(1)),START)
    a.on_candle(bar(0,100000))
    a.request_close(START+MINUTE,o.id)
    a.on_candle(bar(1,80000))
    assert a.cash==D(60000)
    assert a.trades[-1]["net_pnl"]==D(-40000)


def test_deficit_and_revaluation():
    a=account()
    a.submit(OrderRequest(side="long",margin=D(6)),START)
    a.on_candle(bar(0,100000))
    a.on_candle(bar(1,98000))
    state=a.snapshot()
    assert state["variation_margin"]==D(-24000)
    assert state["margin_shortfall"]==D(14000)
    assert state["available"]==0
    assert state["equity"]==D(76000)
    assert state["position"]["liquidation_price"] is None
