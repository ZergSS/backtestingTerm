"""13.7: advisory discovery, current exchange specs and safe retry classification."""
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock
import ssl
import asyncio

import httpx
import pytest
from pydantic import ValidationError

from app.strategies.models import RunRequest
from app.strategies.parameter_hints import numeric_hints
from app.providers.network import ReliableTransport, RequestPacer, permanent_download_failure


def test_numeric_hints_static_no_execution():
    payload={"kind":"python","source":"""
raise RuntimeError('must never execute')
class Strategy:
    def __init__(self, environment, ema_period=200, sl=2.5, offset=-3, flag=True, dynamic=unknown()):
        pass
""","parameters":{"ema_period":{"value_type":"int","value":"300"}}}
    hints={v["name"]:v for v in numeric_hints(payload)}
    assert set(hints)=={"ema_period","sl","offset"}
    assert hints["ema_period"]["value"]=="300" and hints["ema_period"]["source"]=="saved"
    assert hints["sl"]["value_type"]=="float"
    assert hints["offset"]["value"]=="-3"
    assert [v["name"] for v in numeric_hints({**payload,"project_snapshot":"published"})]==["ema_period"]


def test_current_specification_bybit_and_moex(monkeypatch):
    asyncio.run(check_specification(monkeypatch))


async def check_specification(monkeypatch):
    from app import main
    row={"symbol":"ENAUSDT","lotSizeFilter":{"qtyStep":"1","minOrderQty":"1","minNotionalValue":"5","maxOrderQty":"5160000","maxMktOrderQty":"1290000"},
         "priceFilter":{"tickSize":"0.00001","minPrice":"0.00001","maxPrice":"199.99998"},"leverageFilter":{"maxLeverage":"75.00","leverageStep":"0.01"}}
    def bybit(_):
        return httpx.AsyncClient(base_url="https://bybit.test",transport=httpx.MockTransport(
            lambda req:httpx.Response(200,json={"retCode":0,"result":{"list":[row]}})))
    def moex(_):
        return httpx.AsyncClient(base_url="https://moex.test",transport=httpx.MockTransport(
            lambda req:httpx.Response(200,json={"securities":{"columns":["SECID","LOTSIZE","MINSTEP","CURRENCYID"],"data":[["SBER",10,"0.01","SUR"]]}})))
    monkeypatch.setattr(main,"bybit_client",bybit)
    monkeypatch.setattr(main,"moex_client",moex)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=main.app),base_url="http://test") as client:
        for query,step,tick in (("exchange=bybit&market=linear&symbol=enausdt","1","0.00001"),
                                ("exchange=moex&market=shares&symbol=SBER","10","0.01")):
            response=await client.get("/api/market/instrument-specification?"+query)
            assert response.status_code==200,response.text
            data=response.json()
            assert data["source"]=="current_exchange"
            assert data["fields"]["quantity_step"]==step
            assert data["fields"]["price_step"]==tick
        assert (await client.get("/api/market/instrument-specification?exchange=bybit&market=shares&symbol=SBER")).status_code==422


def test_specification_provenance_requires_override():
    today=datetime(2025,12,1,tzinfo=UTC)
    instrument={"exchange":"bybit","market":"linear","symbol":"ENAUSDT"}
    request={"strategy_id":"a"*32,"revision":1,"instrument":instrument,"start":today,"warmup_start":today,
             "end":today+timedelta(days=1),"config":{"quantity_step":"1"},
             "specification_origin":{"instrument":instrument,"observed_at":today,"fields":{"quantity_step":"1"},"mode":"current_snapshot"}}
    RunRequest.model_validate(request)
    with pytest.raises(ValidationError,match="manual_override"):
        RunRequest.model_validate({**request,"config":{"quantity_step":"2"}})
    RunRequest.model_validate({**request,"config":{"quantity_step":"2"},"specification_origin":{**request["specification_origin"],"mode":"manual_override"}})
    with pytest.raises(ValidationError,match="instrument mismatch"):
        RunRequest.model_validate({**request,"instrument":{**instrument,"symbol":"BTCUSDT"}})


def test_tls_eof_retries_but_certificate_never_retries(monkeypatch):
    asyncio.run(check_transport(monkeypatch))


async def check_transport(monkeypatch):
    pacer=RequestPacer(0)
    monkeypatch.setattr(pacer,"wait",AsyncMock())
    monkeypatch.setattr("app.providers.network.asyncio.sleep",AsyncMock())
    transport=ReliableTransport(pacer,attempts=3)
    await transport.inner.aclose()
    calls=[]
    def handler(req):
        calls.append(req)
        if len(calls)==1:
            raise httpx.ConnectError("Unexpected EOF") from ssl.SSLEOFError("UNEXPECTED_EOF_WHILE_READING")
        return httpx.Response(200,json={"ok":True})
    transport.inner=httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as client:
        assert (await client.get("https://test.invalid")).status_code==200
    assert len(calls)==2
    calls.clear()
    def bad_certificate(req):
        calls.append(req)
        raise httpx.ConnectError("TLS failure") from ssl.SSLCertVerificationError("CERTIFICATE_VERIFY_FAILED")
    transport=ReliableTransport(pacer,attempts=3)
    await transport.inner.aclose()
    transport.inner=httpx.MockTransport(bad_certificate)
    async with httpx.AsyncClient(transport=transport) as client:
        with pytest.raises(httpx.ConnectError) as error:
            await client.get("https://test.invalid")
    assert len(calls)==1
    assert permanent_download_failure(error.value)
    assert not permanent_download_failure(ssl.SSLEOFError("UNEXPECTED_EOF_WHILE_READING"))
