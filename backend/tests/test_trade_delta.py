import gzip
import io
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import pytest

from app.market_data.delta import (
    DeltaArchive, DeltaRequest, calculate_delta, parse_trade_delta,
)
from app.providers.base import ProviderError

DAY = datetime(2025,12,1,tzinfo=UTC)
S = int(DAY.timestamp())
NEXT = DAY+timedelta(days=1)

@pytest.fixture
def anyio_backend():
    return "asyncio"


def archive(rows, header="timestamp,symbol,side,size"):
    return io.BytesIO(gzip.compress((header+"\n"+"\n".join(rows)+"\n").encode()))


def sample():
    return parse_trade_delta(archive([
        f"{S+1},ENAUSDT,Buy,8", f"{S+2},ENAUSDT,Sell,10",
        f"{S+3},ENAUSDT,Buy,1", f"{S+30},ENAUSDT,Sell,2",
        f"{S+31},ENAUSDT,Buy,4",
    ]), DAY,"ENAUSDT")


def interval(start,end,volume):
    return {"open_time":DAY+timedelta(seconds=start),"close_time":DAY+timedelta(seconds=end),"volume":volume}


def body(bars,**changes):
    return DeltaRequest.model_validate({"exchange":"bybit","market":"linear","symbol":"ENAUSDT",
                                       "as_of":DAY+timedelta(minutes=1),"bars":bars,**changes})


def test_exact_ask_bid_and_intrabar_extrema():
    parts = sample()
    assert parts[S].json()=={"ask":9,"bid":10,"open":0,"high":8,"low":-2,"close":-1}
    assert parts[S+30].json()=={"ask":4,"bid":2,"open":0,"high":2,"low":-2,"close":2}
    assert parts[S].append(parts[S+30]).json()=={"ask":13,"bid":12,"open":0,"high":8,"low":-3,"close":1}


@pytest.mark.parametrize("line", [f"{S+1},ENAUSDT,Unknown,8",f"{S+1},ENAUSDT,Buy,-8",
                                 f"{S+1},BTCUSDT,Buy,8",f"{S-1},ENAUSDT,Buy,8"])
def test_invalid_archive_never_falls_back(line):
    with pytest.raises(ValueError):
        parse_trade_delta(archive([line]),DAY,"ENAUSDT")


def test_out_of_order_trades_within_bucket_are_sorted_before_extrema():
    parts = parse_trade_delta(archive([
        f"{S+3},ENAUSDT,Buy,1", f"{S+1},ENAUSDT,Buy,8",
        f"{S+2},ENAUSDT,Sell,10",
    ]), DAY,"ENAUSDT")
    assert parts[S].json()=={"ask":9,"bid":10,"open":0,"high":8,"low":-2,"close":-1}


def test_missing_side_is_not_inferred():
    with pytest.raises(ValueError,match="aggressor side"):
        parse_trade_delta(archive([f"{S+1},5,8"],"timestamp,price,size"),DAY,"ENAUSDT")


@pytest.mark.anyio
async def test_exact_data_only_for_closed_intervals():
    store = DeltaArchive()
    store.get = AsyncMock(return_value=sample())
    result=await calculate_delta(body([interval(0,30,19),interval(30,60,6)]),store,now=NEXT)
    assert [r["delta"]["close"] for r in result["bars"]]==[-1,2]
    assert result["incomplete"]==0
    store.get.assert_awaited_once_with("ENAUSDT",DAY)
    combined=await calculate_delta(body([interval(0,60,25)]),store,now=NEXT)
    assert combined["bars"][0]["delta"]["close"]==1
    assert combined["bars"][0]["delta"]["low"]==-3
    with pytest.raises(ValueError):
        body([interval(0,30,19),interval(30,60,6)],as_of=DAY+timedelta(seconds=30))


@pytest.mark.anyio
async def test_unavailable_missing_trade_volume_and_today_never_show_estimate():
    store=DeltaArchive()
    store.get=AsyncMock(return_value=sample())
    mismatch=await calculate_delta(body([interval(0,30,20)]),store,now=NEXT)
    assert mismatch["bars"][0]["delta"] is None and mismatch["incomplete"]==1
    store.get=AsyncMock(side_effect=ProviderError("unavailable"))
    missing=await calculate_delta(body([interval(0,30,19)]),store,now=NEXT)
    assert missing["bars"][0]["delta"] is None and missing["errors"]==["unavailable"]
    store.get.reset_mock()
    incomplete=await calculate_delta(body([interval(0,30,19)]),store,now=DAY+timedelta(hours=1))
    assert incomplete["limited"] and incomplete["bars"][0]["delta"] is None
    store.get.assert_not_awaited()
    with pytest.raises(ValueError,match="Bybit"):
        await calculate_delta(body([interval(0,30,19)],exchange="moex",market="shares",symbol="SBER"),store,now=NEXT)


@pytest.mark.anyio
async def test_no_partial_week_or_month_and_recent_limit():
    store=DeltaArchive()
    store.get=AsyncMock(return_value={})
    bars=[interval(i*86400,(i+1)*86400,0) for i in range(9)]
    result=await calculate_delta(body(bars,as_of=DAY+timedelta(days=9)),store,now=DAY+timedelta(days=10))
    assert store.get.await_count==7
    assert result["limited"] and all(r["delta"] is None for r in result["bars"][:2])
    assert all(r["delta"]["close"]==0 for r in result["bars"][2:])
    store.get.reset_mock()
    result=await calculate_delta(body([interval(0,9*86400,0)],as_of=DAY+timedelta(days=9)),store,now=DAY+timedelta(days=10))
    assert result["bars"][0]["delta"] is None
    store.get.assert_not_awaited()


def test_http_delta_endpoint(monkeypatch):
    from fastapi.testclient import TestClient
    from app.main import app
    with TestClient(app) as client:
        monkeypatch.setattr(app.state.delta_archive,"get",AsyncMock(return_value=sample()))
        result=client.post("/api/indicators/delta",json=body([interval(0,30,19)]).model_dump(mode="json"))
        assert result.status_code==200,result.text
        assert result.json()["bars"][0]["delta"]["close"]==-1


@pytest.mark.anyio
async def test_cached_day_is_not_blocked_by_archive_download():
    import asyncio
    store=DeltaArchive()
    store.days[("ENAUSDT",DAY)] = sample()
    async with store.lock:
        # Simulates another day holding the download lock.
        rows=await asyncio.wait_for(store.get("ENAUSDT",DAY),timeout=0.1)
        assert rows[S].close == -1


@pytest.mark.anyio
async def test_delta_reports_specific_reason_for_hour_without_data():
    store=DeltaArchive()
    store.get=AsyncMock(return_value=sample())
    result=await calculate_delta(body([interval(0,3600,100)],as_of=DAY+timedelta(hours=1)),store,now=NEXT)
    assert result["bars"][0]["delta"] is None
    assert "Объём не совпадает" in result["bars"][0]["reason"]
    store.get=AsyncMock(side_effect=ProviderError("archive failure"))
    result=await calculate_delta(body([interval(0,3600,25)],as_of=DAY+timedelta(hours=1)),store,now=NEXT)
    assert result["bars"][0]["reason"]=="archive failure"


def test_persistent_delta_cache_exact_and_corruption(tmp_path):
    from app.market_data.delta import DeltaDiskCache
    cache=DeltaDiskCache(tmp_path)
    rows=sample()
    cache.put("ENAUSDT",DAY,rows)
    assert DeltaDiskCache(tmp_path).get("ENAUSDT",DAY)==rows
    assert cache.get("BTCUSDT",DAY) is None
    cache.path("ENAUSDT",DAY).write_text("{}")
    assert cache.get("ENAUSDT",DAY) is None


@pytest.mark.anyio
async def test_delta_parallel_days_dedup_and_persistence(tmp_path,monkeypatch):
    import asyncio
    import app.market_data.delta as module
    started=[]
    release=asyncio.Event()
    async def download(symbol,day,progress):
        started.append(day)
        progress({"phase":"downloading","bytes":123})
        await release.wait()
        return sample() if day==DAY else {}
    monkeypatch.setattr(module,"download_trade_delta",download)
    store=DeltaArchive(tmp_path)
    first=asyncio.create_task(store.get("ENAUSDT",DAY))
    duplicate=asyncio.create_task(store.get("ENAUSDT",DAY))
    second=asyncio.create_task(store.get("ENAUSDT",NEXT))
    for _ in range(100):
        if len(started)==2: break
        await asyncio.sleep(.01)
    assert sorted(started)==[DAY,NEXT]
    assert len(store.status("ENAUSDT"))==2
    release.set()
    a,b,c=await asyncio.gather(first,duplicate,second)
    assert a==b==sample() and c=={}
    assert not store.status("ENAUSDT")
    restarted=DeltaArchive(tmp_path)
    assert await restarted.get("ENAUSDT",DAY)==a
    assert len(started)==2


def test_progress_endpoint():
    from fastapi.testclient import TestClient
    from app.main import app
    with TestClient(app) as client:
        assert client.get("/api/indicators/delta/progress?symbol=BTCUSDT").json()=={"days":[]}
        assert client.get("/api/indicators/delta/progress?symbol=../BTCUSDT").status_code==422
