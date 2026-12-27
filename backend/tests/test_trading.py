from datetime import UTC, datetime, timedelta
from decimal import Decimal as D

import pytest

from app.models.market import Candle
from app.trading import AccountConfig, OrderRequest, TradingEngine

START = datetime(2024, 1, 1, tzinfo=UTC)


def bar(index, op=100, hi=110, lo=90, close=100):
    start = START + timedelta(minutes=index)
    return Candle(open_time=start, close_time=start + timedelta(minutes=1),
                  open=op, high=hi, low=lo, close=close, volume=10)


def test_market_cannot_fill_candle_already_in_progress():
    now = START + timedelta(seconds=15)
    account = TradingEngine(AccountConfig(), now, D("100"))
    account.submit(OrderRequest(side="long", margin=D("10"), leverage=15), now)
    account.on_candle(bar(0))
    assert account.position is None
    account.on_candle(bar(1))
    assert account.position.quantity == D("1.5")
    assert account.cash == D("989.91750")


def test_short_close_and_fees():
    account = TradingEngine(AccountConfig(balance=D("1000"), fee_rate=D("0.001")), START)
    account.submit(OrderRequest(side="short", margin=D("100"), leverage=2), START)
    account.on_candle(bar(0))
    account.request_close(START + timedelta(minutes=1))
    account.on_candle(bar(1, op=90, hi=95, lo=85, close=90))
    assert account.position is None
    assert account.trades[0]["gross_pnl"] == D("20")
    assert account.cash == D("1019.62")


def test_stop_wins_when_both_levels_touched():
    account = TradingEngine(AccountConfig(fee_rate=D("0")), START)
    account.submit(OrderRequest(side="long", margin=D("100"),
                                stop_loss=D("95"), take_profit=D("105")), START)
    account.on_candle(bar(0, hi=102, lo=98))
    account.on_candle(bar(1))
    assert account.trades[0]["reason"] == "stop_loss"
    assert account.cash == D("995")


def test_limit_reservation_and_cancel():
    account = TradingEngine(AccountConfig(), START)
    order = account.submit(OrderRequest(side="long", kind="limit", price=D("80"),
                                        margin=D("100"), leverage=2), START)
    assert account.snapshot()["available"] == D("899.89")
    account.on_candle(bar(0))
    assert account.position is None
    account.cancel(order.id)
    assert account.snapshot()["available"] == D("1000")


def test_reject_insufficient_balance():
    account = TradingEngine(AccountConfig(), START)
    with pytest.raises(ValueError, match="Insufficient"):
        account.submit(OrderRequest(side="long", margin=D("1000"), leverage=15), START)
