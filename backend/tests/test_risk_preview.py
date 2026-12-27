from datetime import UTC, datetime
from decimal import Decimal as D

import pytest

from app.risk_preview import RiskPreviewRequest, preview
from app.trading import AccountConfig, OrderRequest, TradingEngine

NOW = datetime(2024, 1, 1, tzinfo=UTC)


def account(**kwargs):
    return TradingEngine(AccountConfig(**kwargs), NOW, D(100))


def body(**kwargs):
    return RiskPreviewRequest(**{**dict(side="long", margin=D(100),
        leverage=5, stop_pct=D(2), target_pct=D(4)), **kwargs})


@pytest.mark.parametrize("side,sl,tp,loss,profit", [
    ("long", "98", "104", "10.99", "19.24"),
    ("short", "102", "96", "11.01", "19.26"),
])
def test_preview_fees(side, sl, tp, loss, profit):
    a=account(taker_fee=D(".001"), maker_fee=D(".0005"))
    result=preview(a,body(side=side),NOW)
    assert result["quantity"]==D(5)
    assert result["stop_loss"]==D(sl)
    assert result["take_profit"]==D(tp)
    assert result["loss"]==D(loss)
    assert result["profit"]==D(profit)
    assert result["required"]==D("100.5")


def test_preview_preserves_account_and_reserves():
    a=account()
    a.submit(OrderRequest(side="long",kind="limit",price=D(80),margin=D(100)),NOW)
    before=a.snapshot()
    result=preview(a,body(),NOW)
    assert result["available"]==before["available"]
    assert a.snapshot()==before


@pytest.mark.parametrize("side",["long","short"])
def test_risk_budget(side):
    a=account(fee_rate=D(".001"),quantity_step=D(".01"))
    result=preview(a,body(side=side,risk_pct=D(".5")),NOW)
    assert D(0)<result["loss"]<=D(5)
    assert result["margin"]<=D(100)
    assert result["quantity"]%D(".01")==0
    assert result["risk_pct"]<=D(".5")


def test_stop_beyond_liquidation_rejected():
    with pytest.raises(ValueError,match="liquidation"):
        preview(account(),body(leverage=20,stop_pct=D(10)),NOW)


def test_too_little_available():
    with pytest.raises(ValueError,match="Insufficient"):
        preview(account(balance=D(10)),body(),NOW)


def test_unreachable_risk_budget():
    with pytest.raises(ValueError,match="No valid order"):
        preview(account(quantity_step=D(1),min_quantity=D(1)),
                body(risk_pct=D(".0001")),NOW)


@pytest.mark.parametrize("settings",[
    {"historical_risk":True},
])
def test_unsupported_account(settings):
    with pytest.raises(ValueError):
        preview(account(**settings),body(),NOW)


def test_price_and_quantity_rounding():
    a=account(price_step=D(".5"),quantity_step=D(".1"),slippage_bps=D(10))
    result=preview(a,body(),NOW)
    assert result["entry"]==D("100.5")
    assert result["quantity"]%D(".1")==0
    assert result["stop_loss"]%D(".5")==0
    assert result["take_profit"]%D(".5")==0


def test_cross_preview_preserves_account():
    a=account(margin_mode="cross")
    before=a.snapshot()
    result=preview(a,body(),NOW)
    assert result["model"]=="cross"
    assert result["liquidation_price"] is None
    assert result["loss"]>0
    assert a.snapshot()==before
