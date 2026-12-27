from datetime import UTC, datetime, timedelta
from decimal import Decimal as D

import pytest

from app.models.market import Candle
from app.spot import SpotEngine
from app.trading import AccountConfig, OrderRequest

START = datetime(2024, 1, 1, tzinfo=UTC)
MINUTE = timedelta(minutes=1)


def bar(i, price=100, high=None, low=None):
    return Candle(open_time=START+i*MINUTE, close_time=START+(i+1)*MINUTE,
                  open=price, high=price if high is None else high,
                  low=price if low is None else low, close=price, volume=10)


def account(fee="0"):
    return SpotEngine(AccountConfig(fee_rate=D(fee)), START, D(100))


def buy(a, amount="100", i=0, price=100, **kwargs):
    order = a.submit(OrderRequest(side="long", margin=D(amount), **kwargs), START+i*MINUTE)
    a.on_candle(bar(i, price))
    return order


def test_buy_inventory_and_quote_fee():
    a = account(".001")
    buy(a, "500")
    assert a.cash == D("499.5")
    assert a.units() == D(5)
    assert a.snapshot()["equity"] == D("999.5")


def test_fifo_sale_across_two_lots():
    a = account()
    buy(a)
    buy(a, "200", 1, 200)
    a.submit(OrderRequest(side="short", margin=D("1.5")), START+2*MINUTE)
    a.on_candle(bar(2, 300))
    assert a.units() == D(".5")
    assert a.snapshot()["average_entry"] == D(200)
    assert a.snapshot()["realized_pnl"] == D(250)
    assert a.cash == D(1150)


def test_reserve_and_cancel_sell():
    a = account()
    buy(a)
    o = a.submit(OrderRequest(side="short", kind="limit", price=D(120),
                              margin=D(".6")), START+MINUTE)
    assert a.snapshot()["base_available"] == D(".4")
    with pytest.raises(ValueError, match="Insufficient"):
        a.submit(OrderRequest(side="short", margin=D(".5")), START+MINUTE)
    a.cancel(o.id)
    assert a.snapshot()["base_available"] == D(1)


def test_no_short_or_leverage():
    a = account()
    with pytest.raises(ValueError, match="Insufficient"):
        a.submit(OrderRequest(side="short", margin=D(1)), START)
    with pytest.raises(ValueError, match="leverage"):
        a.submit(OrderRequest(side="long", margin=D(100), leverage=2), START)


def test_stop_cancels_reserved_sale():
    a = account()
    buy(a, stop_loss=D(90))
    o = a.submit(OrderRequest(side="short", kind="limit", price=D(120),
                              margin=D(1)), START+MINUTE)
    a.on_candle(bar(1, 85, high=125, low=80))
    assert o.status == "cancelled"
    assert a.units() == 0
    assert a.cash == D(985)
    assert a.trades[-1]["reason"] == "stop_loss"


def test_spot_survives_price_collapse_without_liquidation():
    a = account()
    buy(a)
    a.on_candle(bar(1, 1))
    assert a.units() == 1
    assert a.snapshot()["equity"] == D(901)
    assert a.snapshot()["position"]["liquidation_price"] is None


def test_partial_sale_fees_and_conservation():
    a = account(".001")
    buy(a, "500")
    a.submit(OrderRequest(side="short", margin=D(2)), START+MINUTE)
    a.on_candle(bar(1, 120))
    assert a.units() == 3
    assert a.cash == D("739.26")
    assert a.trades[0]["net_pnl"] == D("39.56")
    assert a.snapshot()["equity"] == D("1099.26")


def test_no_scenario_funding_in_spot():
    with pytest.raises(ValueError, match="derivatives"):
        SpotEngine(AccountConfig(funding_rate=D(".001")), START)
