import asyncio
from datetime import UTC, datetime, timedelta
from decimal import Decimal as D

import httpx
import pytest

from app.models.market import Candle
from app.providers.moex import MoexProvider
from app.providers.base import ProviderError
from app.spot import SpotEngine
from app.trading import AccountConfig, OrderRequest

START = datetime(2024, 1, 5, 15, tzinfo=UTC)
MINUTE = timedelta(minutes=1)


def bar(t, price):
    return Candle(open_time=t,close_time=t+MINUTE,open=price,high=price,
                  low=price,close=price,volume=100)


def account():
    return SpotEngine(AccountConfig(balance=D(100000),quantity_step=D(10),
                      min_quantity=D(10),price_step=D(".01"),
                      max_leverage=D(1),fee_rate=D(".001")), START,D(250))


def test_purchase_rounds_down_to_whole_exchange_lots():
    a=account()
    a.submit(OrderRequest(side="long",margin=D(7600)),START)
    a.on_candle(bar(START,250))
    assert a.units()==30
    assert a.cash==D("92492.5")
    assert a.snapshot()["equity"]==D("99992.5")


def test_sell_requires_whole_lots():
    a=account()
    a.submit(OrderRequest(side="long",margin=D(7600)),START)
    a.on_candle(bar(START,250))
    with pytest.raises(ValueError,match="quantity step"):
        a.submit(OrderRequest(side="short",margin=D(15)),START+MINUTE)
    a.submit(OrderRequest(side="short",margin=D(10)),START+MINUTE)
    a.on_candle(bar(START+MINUTE,260))
    assert a.units()==20
    assert a.trades[-1]["net_pnl"]==D("94.9")


def test_weekend_gap_waits_for_next_available_bar():
    a=account()
    o=a.submit(OrderRequest(side="long",margin=D(5000)),START+MINUTE)
    assert a.units()==0
    a.on_candle(bar(START+timedelta(days=3),255))
    assert o.status=="filled"
    assert a.units()==10


@pytest.mark.parametrize("currency,lot,valid",[("SUR",10,True),("USD",10,False),("SUR",0,False)])
def test_share_specification(currency,lot,valid):
    async def run():
        def handler(request):
            assert "/boards/TQBR/securities/SBER.json" in request.url.path
            return httpx.Response(200,json={"securities":{
                "columns":["SECID","CURRENCYID","LOTSIZE","MINSTEP"],
                "data":[["SBER",currency,lot,.01]]}})
        async with httpx.AsyncClient(base_url="https://iss.moex.com",
                                     transport=httpx.MockTransport(handler)) as client:
            provider=MoexProvider(client)
            if valid:
                spec=await provider.share_limits("SBER")
                assert spec["quantity_step"]==D(10)
                assert spec["price_step"]==D(".01")
                assert spec["max_leverage"]==1
            else:
                with pytest.raises(ProviderError):
                    await provider.share_limits("SBER")
    asyncio.run(run())
