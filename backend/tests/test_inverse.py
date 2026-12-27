from datetime import UTC, datetime, timedelta
from decimal import Decimal as D

import pytest

from app.inverse import InverseEngine
from app.models.market import Candle
from app.trading import AccountConfig, OrderRequest

START = datetime(2024, 1, 1, tzinfo=UTC)
MINUTE = timedelta(minutes=1)


def bar(i, price):
    return Candle(open_time=START+i*MINUTE, close_time=START+(i+1)*MINUTE,
                  open=price, high=price, low=price, close=price, volume=10)


def account(fee="0", **kwargs):
    return InverseEngine(AccountConfig(balance=D(".01"), fee_rate=D(fee),
                         quantity_step=D(1), min_quantity=D(1), **kwargs),
                         START, D(100000))


def open_position(a, side="long", leverage=10, **kwargs):
    order = a.submit(OrderRequest(side=side, margin=D(".001"),
                                   leverage=leverage, **kwargs), START)
    a.on_candle(bar(0, 100000))
    assert order.status == "filled"
    return order


def near(value, expected):
    assert abs(value-expected) < D("1e-20")


@pytest.mark.parametrize("side,exit_price", [("long", 105000), ("short", 95000)])
def test_inverse_pnl_and_fees(side, exit_price):
    a = account(".001")
    order = open_position(a, side)
    p = a.positions[order.id]
    assert p.quantity == D(1000)
    assert p.margin == D(".001")
    assert p.entry_fee == D(".00001")
    a.request_close(START+MINUTE, order.id)
    a.on_candle(bar(1, exit_price))
    gross = D(1000)*(1/D(100000)-1/D(exit_price))*(1 if side=="long" else -1)
    expected = gross-D(".00001")-D(1000)/D(exit_price)*D(".001")
    near(a.trades[-1]["net_pnl"], expected)
    near(a.cash, D(".01")+expected)
    assert not a.positions


@pytest.mark.parametrize("side", ["long", "short"])
def test_inverse_breakeven(side):
    a = account(".001")
    open_position(a, side)
    p = a.position
    price = a.breakeven(p)
    near(a.pnl(p, price)-p.entry_fee-p.quantity/price*a.fee(), D(0))


@pytest.mark.parametrize("side", ["long", "short"])
def test_inverse_liquidation_equation(side):
    a = account(".001")
    open_position(a, side)
    p = a.position
    price = a.liquidation_price(p)
    near(p.margin+a.pnl(p, price),
         p.quantity/price*(a.config.maintenance_rate+a.fee()))
    gap = float(price*D(".99" if side=="long" else "1.01"))
    a.on_candle(bar(1, gap))
    assert a.position is None
    assert a.trades[-1]["reason"] == "liquidation"


def test_inverse_short_one_x_has_no_finite_liquidation():
    a = account()
    open_position(a, "short", leverage=1)
    assert a.snapshot()["position"]["liquidation_price"] is None
    a.on_candle(bar(1, 1000000))
    assert a.position is not None


def test_inverse_partial_close():
    a = account()
    order = open_position(a)
    a.request_close(START+MINUTE, order.id, D(".5"))
    a.on_candle(bar(1, 105000))
    p = a.position
    assert p.quantity == D(500)
    assert p.margin == D(".0005")
    near(a.trades[-1]["net_pnl"], D(500)*(1/D(100000)-1/D(105000)))
    near(a.snapshot()["equity"], D(".01")+D(1000)*(1/D(100000)-1/D(105000)))


def test_inverse_protection_in_coin():
    a = account()
    open_position(a, take_profit=D(".0005"), tp_mode="pnl")
    p = a.position
    near(a.pnl(p,p.take_profit), D(".0005"))


def test_inverse_rejects_unsupported_risk_mode():
    with pytest.raises(ValueError, match="isolated"):
        account(margin_mode="cross")


def test_inverse_market_order_no_lookahead():
    now=START+timedelta(seconds=30)
    a=InverseEngine(AccountConfig(balance=D(".01"),quantity_step=D(1)),now,D(100000))
    a.submit(OrderRequest(side="long",margin=D(".001"),leverage=10),now)
    a.on_candle(bar(0,100000))
    assert a.position is None
    a.on_candle(bar(1,100000))
    assert a.position.quantity==D(1000)
