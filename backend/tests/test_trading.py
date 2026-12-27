from datetime import UTC, datetime, timedelta
from decimal import Decimal as D

import pytest

from app.models.market import Candle
from app.trading import AccountConfig, OrderRequest, TradingEngine, RiskTier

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
    account.on_candle(bar(1, hi=101, lo=99))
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


def test_risk_tier_rejects_excess_leverage():
    tier = RiskTier(limit=D("1000"), maintenance_rate=D(".01"),
                    max_leverage=D("10"), deduction=D("0"))
    account = TradingEngine(AccountConfig(use_risk_tiers=True, risk_tiers=[tier]), START)
    with pytest.raises(ValueError, match="risk tier"):
        account.submit(OrderRequest(side="long", margin=D("10"), leverage=15), START)


def test_tier_liquidation_with_deduction():
    tier = RiskTier(limit=D("10000"), maintenance_rate=D(".01"),
                    max_leverage=D("20"), deduction=D("2"))
    account = TradingEngine(AccountConfig(use_risk_tiers=True, risk_tiers=[tier],
                                          fee_rate=D("0")), START)
    account.submit(OrderRequest(side="long", margin=D("100"), leverage=5), START)
    account.on_candle(bar(0, hi=101, lo=99))
    assert account.liquidation_price(account.position) == (D("100")-D("102")/5)/D(".99")


@pytest.mark.parametrize("side", ["long", "short"])
def test_trailing_uses_previous_closed_bar(side):
    account = TradingEngine(AccountConfig(fee_rate=D("0")), START)
    order = account.submit(OrderRequest(side=side, margin=D("100")), START)
    account.on_candle(bar(0, hi=101, lo=99))
    account.set_trailing(order.id, D("5"))
    if side == "long":
        account.on_candle(bar(1, op=100, hi=112, lo=96, close=110))
        assert account.position.trailing_stop == D("104.5")
        account.on_candle(bar(2, op=110, hi=111, lo=104, close=106))
        expected = D("104.5")
    else:
        account.on_candle(bar(1, op=100, hi=104, lo=88, close=90))
        assert account.position.trailing_stop == D("94.5")
        account.on_candle(bar(2, op=90, hi=95, lo=89, close=94))
        expected = D("94.5")
    assert account.position is None
    assert account.trades[-1]["reason"] == "trailing_stop"
    assert account.trades[-1]["exit"] == expected


def test_breakeven_includes_fees():
    account = TradingEngine(AccountConfig(fee_rate=D(".001")), START)
    account.submit(OrderRequest(side="long", margin=D("100")), START)
    account.on_candle(bar(0, hi=101, lo=99))
    p = account.position
    be = account.breakeven(p)
    assert abs((be-p.entry)*p.quantity-p.entry_fee-be*p.quantity*D(".001")) < D("1e-20")


def test_historical_mark_liquidates_without_trade_price_crossing():
    account = TradingEngine(AccountConfig(historical_risk=True, fee_rate=D("0")), START)
    first, second = bar(0, hi=101, lo=99), bar(1, hi=101, lo=99)
    account.risk_marks[first.close_time] = (D(100),D(101),D(99),D(100))
    account.risk_marks[second.close_time] = (D(100),D(101),D(80),D(90))
    account.submit(OrderRequest(side="long", margin=D("100"), leverage=10), START)
    account.on_candle(first)
    assert account.position is not None
    account.on_candle(second)
    assert account.trades[-1]["reason"] == "liquidation"


def test_cross_collateral_survives_isolated_liquidation():
    account = TradingEngine(AccountConfig(margin_mode="cross", fee_rate=D("0")), START)
    account.submit(OrderRequest(side="long", margin=D("100"), leverage=10), START)
    account.on_candle(bar(0, hi=101, lo=99))
    account.on_candle(bar(1, op=100, hi=101, lo=80, close=80))
    assert account.position is not None
    assert account.snapshot()["equity"] == D("800")
    assert account.snapshot()["available"] == D("700")
    assert account.snapshot()["position"]["liquidation_price"] is None


def test_cross_liquidation_cancels_pending_and_preserves_accounting():
    account = TradingEngine(AccountConfig(margin_mode="cross", fee_rate=D("0")), START)
    account.submit(OrderRequest(side="long", margin=D("100"), leverage=20), START)
    account.on_candle(bar(0, hi=101, lo=99))
    pending = account.submit(OrderRequest(side="long", kind="limit", price=D("40"),
                                          margin=D("10")), START+timedelta(minutes=1))
    account.on_candle(bar(1, op=100, hi=101, lo=40, close=45))
    assert not account.positions
    assert pending.status == "cancelled"
    assert account.trades[-1]["reason"] == "cross_liquidation"
    assert account.cash >= 0
    assert account.cash == account.config.balance + account.snapshot()["realized_pnl"]


def test_cross_opposite_positions_share_equity():
    account = TradingEngine(AccountConfig(margin_mode="cross", fee_rate=D("0")), START)
    for side in ("long", "short"):
        account.submit(OrderRequest(side=side, margin=D("100"), leverage=10), START)
    account.on_candle(bar(0, hi=101, lo=99))
    account.on_candle(bar(1, op=100, hi=150, lo=50, close=70))
    assert len(account.positions) == 2
    assert account.snapshot()["equity"] == D("1000")
    assert account.snapshot()["maintenance_margin"] == D("7")


def test_cross_gap_deficit_is_recorded():
    account = TradingEngine(AccountConfig(margin_mode="cross", fee_rate=D("0")), START)
    account.submit(OrderRequest(side="short", margin=D("100"), leverage=10), START)
    account.on_candle(bar(0, hi=101, lo=99))
    account.on_candle(bar(1, op=250, hi=260, lo=240, close=250))
    assert account.cash == 0
    assert account.trades[-1]["bankruptcy_adjustment"] == D("500")
    assert account.snapshot()["realized_pnl"] == -account.config.balance


@pytest.mark.parametrize("kind", ["market", "limit", "stop"])
def test_small_decimal_price_order(kind):
    account=TradingEngine(AccountConfig(price_step=D("0.00001"), fee_rate=D(0)),
                          START,D("0.05841"))
    order=account.submit(OrderRequest(side="short", kind=kind, margin=D(5),
        leverage=15, price=None if kind=="market" else D("0.05812"),
        stop_loss=D(2),take_profit=D(3),sl_mode="price_pct",tp_mode="price_pct"),START)
    assert order.status=="pending"


def test_reject_fractional_tick_with_price_details():
    account=TradingEngine(AccountConfig(price_step=D("0.00001")),START,D("0.05841"))
    with pytest.raises(ValueError,match="tick size"):
        account.submit(OrderRequest(side="short",kind="stop",margin=D(5),
                                    price=D("0.058120000001")),START)


@pytest.mark.parametrize("side,exit_price", [("long", 110), ("short", 90)])
@pytest.mark.parametrize("mode", ["isolated", "cross"])
def test_moex_share_margin_round_trip(side, exit_price, mode):
    account = TradingEngine(AccountConfig(balance=D(100000), fee_rate=D(0),
        quantity_step=D(10), min_quantity=D(10), price_step=D(".01"),
        max_leverage=D(5), margin_mode=mode), START, D(100))
    order = account.submit(OrderRequest(side=side, margin=D(1250), leverage=2), START)
    account.on_candle(bar(0, hi=101, lo=99))
    assert order.status == "filled"
    assert account.position.quantity == D(20)
    assert account.position.margin == D(1000)
    account.request_close(START+timedelta(minutes=1))
    account.on_candle(bar(1, op=exit_price, hi=exit_price+1,
                          lo=exit_price-1, close=exit_price))
    assert account.position is None
    assert account.cash == D(100200)


def test_moex_scenario_leverage_limit():
    account = TradingEngine(AccountConfig(max_leverage=D(5)), START, D(100))
    with pytest.raises(ValueError, match="Leverage"):
        account.submit(OrderRequest(side="short", margin=D(1000), leverage=6), START)


def test_protection_edit_during_bar_is_causal():
    a=TradingEngine(AccountConfig(fee_rate=D(0)),START,D(100))
    order=a.submit(OrderRequest(side="long",margin=D(100),stop_loss=D(90),take_profit=D(120)),START)
    a.on_candle(bar(0,hi=101,lo=99))
    a.schedule_protection(order.id,D(95),D(105),"price","price",START+timedelta(seconds=90))
    a.on_candle(bar(1,hi=110,lo=94))
    assert a.position is not None
    assert a.position.stop_loss==90
    a.on_candle(bar(2,hi=104,lo=94))
    assert a.position is None
    assert a.trades[-1]["exit"]==95


def test_pending_protection_does_not_restore_closed_position():
    a=TradingEngine(AccountConfig(fee_rate=D(0)),START,D(100))
    order=a.submit(OrderRequest(side="long",margin=D(100),stop_loss=D(90)),START)
    a.on_candle(bar(0,hi=101,lo=99))
    a.schedule_protection(order.id,D(95),None,"price","price",START+timedelta(seconds=90))
    a.on_candle(bar(1,hi=101,lo=89))
    assert a.position is None
    a.on_candle(bar(2,hi=101,lo=99))
    assert not a.protection_changes
    assert len(a.trades)==1
