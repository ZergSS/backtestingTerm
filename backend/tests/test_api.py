from fastapi.testclient import TestClient

from app.main import app


def test_health():
    with TestClient(app) as client:
        assert client.get("/api/health").json() == {"status": "ok"}


def test_market_options():
    with TestClient(app) as client:
        data = client.get("/api/market/options").json()
        assert data["exchanges"] == ["bybit", "moex"]
        assert data["timeframes"] == ["30s", "1m", "5m", "15m", "30m", "1h", "4h", "1d", "1w", "1M"]


def test_indicator_endpoint_closed_candle_and_null_warmup():
    payload = {
        "exchange": "bybit", "as_of": "2025-12-01T00:01:00Z",
        "bars": [{"open_time": "2025-12-01T00:00:00Z", "close_time": "2025-12-01T00:01:00Z",
                  "open": 10, "high": 12, "low": 9, "close": 11, "volume": 5}],
        "indicators": [{"id": "s1", "kind": "sma", "period": 1},
                       {"id": "s2", "kind": "sma", "period": 2}],
    }
    with TestClient(app) as client:
        response = client.post("/api/indicators/calculate", json=payload)
        assert response.status_code == 200
        data = response.json()
        assert data["bars"] == 1
        assert data["indicators"]["s1"]["lines"]["value"] == [11]
        assert data["indicators"]["s2"]["lines"]["value"] == [None]
        payload["as_of"] = "2025-12-01T00:00:59Z"
        assert client.post("/api/indicators/calculate", json=payload).status_code == 422


def test_invalid_indicator_calculation_returns_422():
    payload = {
        "exchange": "moex", "as_of": "2025-12-01T00:01:00Z",
        "bars": [{"open_time": "2025-12-01T00:00:00Z", "close_time": "2025-12-01T00:01:00Z",
                  "open": 0, "high": 1, "low": -1, "close": 0, "volume": 5}],
        "indicators": [{"id": "v", "kind": "volatility"}],
    }
    with TestClient(app) as client:
        response = client.post("/api/indicators/calculate", json=payload)
        assert response.status_code == 422
        assert "positive close" in response.json()["detail"]


def test_two_year_replay_starts_with_one_day_buffer(monkeypatch):
    from datetime import datetime, UTC, timedelta
    from app.models.market import Timeframe

    calls=[]
    async def history(provider, exchange, market, symbol, timeframe, start, end):
        calls.append((timeframe,start,end))
        return []

    start=datetime(2020,2,29,12,34,tzinfo=UTC)
    end=datetime(2022,2,28,12,34,tzinfo=UTC)
    payload=dict(exchange="bybit",market="linear",symbol="BTCUSDT",timeframe="1m",
                 start=start.isoformat(),end=end.isoformat(),speed=60)
    monkeypatch.delenv("BYBIT_CA_BUNDLE",raising=False)
    from app.providers.bybit import BybitProvider
    async def native(self,market,symbol,timeframe,start,end):
        calls.append((timeframe,start,end))
        return []
    monkeypatch.setattr(BybitProvider,"get_candles",native)
    with TestClient(app) as client:
        monkeypatch.setattr(app.state.history,"load",history)
        response=client.post("/api/replay",json=payload)
        assert response.status_code==200,response.text
        result=response.json()
        assert datetime.fromisoformat(result["state"]["clock"]["end"])==end
        assert datetime.fromisoformat(result["state"]["buffered_until"])==start+timedelta(days=1)
        assert calls[:2]==[(Timeframe.M1,start,start+timedelta(days=1)),
                       (Timeframe.M1,start-timedelta(days=2),start)]
        assert calls[2][0]==Timeframe.M1 and calls[2][2]==start
        payload["end"]=(end+timedelta(minutes=1)).isoformat()
        response=client.post("/api/replay",json=payload)
        assert response.status_code==422
        assert "24 calendar months" in response.json()["detail"]
        assert len(calls)==3
        client.delete("/api/replay/"+result["id"])


def test_replay_timeframe_context_is_lazy_cached_and_historical(monkeypatch):
    from datetime import UTC,datetime,timedelta
    from app.models.market import Candle,Exchange,Timeframe
    from app.providers.bybit import BybitProvider
    from app.replay.aggregator import bucket_bounds

    start=datetime(2025,6,18,12,34,tzinfo=UTC)
    calls=[]
    async def native(self,market,symbol,timeframe,begin,end):
        calls.append((timeframe,begin,end))
        rows=[]
        cursor,_=bucket_bounds(begin,Exchange.BYBIT,timeframe)
        while cursor<end:
            _,finish=bucket_bounds(cursor,Exchange.BYBIT,timeframe)
            if begin<=cursor and finish<=end:
                rows.append(Candle(open_time=cursor,close_time=finish,open=100,
                                   high=102,low=99,close=101,volume=1))
            cursor=finish
        return rows
    async def base(provider,exchange,market,symbol,timeframe,begin,end):
        return await native(provider,market,symbol,timeframe,begin,end)
    monkeypatch.setattr(BybitProvider,"get_candles",native)
    with TestClient(app) as client:
        monkeypatch.setattr(app.state.history,"load",base)
        payload=dict(exchange="bybit",market="linear",symbol="BTCUSDT",timeframe="1m",
                     start=start.isoformat(),end=(start+timedelta(days=1)).isoformat())
        created=client.post("/api/replay",json=payload)
        assert created.status_code==200,created.text
        key=created.json()["id"]
        assert len(calls)==2
        url=f"/api/replay/{key}/command"
        monthly=client.post(url,json={"action":"timeframe","timeframe":"1M"})
        assert monthly.status_code==200,monthly.text
        data=monthly.json()
        assert len(data["bars"])>=256
        assert all(datetime.fromisoformat(b["available_at"])<=start for b in data["bars"])
        assert all(end<=start for _,_,end in calls[2:])
        assert [f for f,_,_ in calls[2:]]==[Timeframe.MONTH,Timeframe.D1]
        assert client.post(url,json={"action":"timeframe","timeframe":"1m"}).status_code==200
        cached=client.post(url,json={"action":"timeframe","timeframe":"1M"})
        assert cached.status_code==200 and cached.json()["bars"]==data["bars"]
        assert len(calls)==4
        prior=client.get("/api/market/bybit/indicator-history",params=dict(
            market="linear",symbol="BTCUSDT",timeframe="1w",before=start.isoformat()))
        assert prior.status_code==200
        assert len(prior.json())==256
        assert all(datetime.fromisoformat(b["close_time"])<=start for b in prior.json())
        client.delete(f"/api/replay/{key}")


def test_playing_replay_does_not_wait_for_background_page_and_switch_recovers(monkeypatch):
    import asyncio
    from datetime import UTC,datetime,timedelta
    from threading import Event
    from app.models.market import Candle,Timeframe
    from app.providers.base import ProviderError
    import app.main as module

    start=datetime(2025,12,1,tzinfo=UTC)
    first_end=start+timedelta(days=1)
    started,release=Event(),Event()
    calls=[]
    async def history(provider,exchange,market,symbol,timeframe,begin,end):
        calls.append((begin,end))
        if begin>=first_end:
            started.set()
            for _ in range(400):
                if release.is_set():
                    break
                await asyncio.sleep(.01)
            else:
                raise ProviderError("test release timed out")
        return [Candle(open_time=begin+timedelta(minutes=i),
                       close_time=begin+timedelta(minutes=i+1),open=100,
                       high=101,low=99,close=100,volume=1)
                for i in range(int((end-begin).total_seconds()//60))]
    original=module.prepare_replay_chart
    async def context(request,engine,timeframe):
        if timeframe==Timeframe.H1:
            raise ProviderError("simulated context fetch error")
        return await original(request,engine,timeframe)

    with TestClient(app) as client:
        monkeypatch.setattr(app.state.history,"load",history)
        monkeypatch.setattr(module,"prepare_replay_chart",context)
        created=client.post("/api/replay",json=dict(exchange="bybit",market="linear",
            symbol="BTCUSDT",timeframe="1m",start=start.isoformat(),
            end=(start+timedelta(days=2)).isoformat(),speed=1))
        assert created.status_code==200,created.text
        key=created.json()["id"]
        url="/api/replay/"+key
        try:
            seek=client.post(url+"/command",json={"action":"seek","position":(first_end-timedelta(hours=2)).isoformat()})
            assert seek.status_code==200,seek.text
            playing=client.post(url+"/command",json={"action":"play"})
            assert playing.status_code==200 and playing.json()["clock"]["state"]=="playing"
            assert started.wait(1)
            assert not release.is_set()
            status=client.get(url).json()["state"]
            assert status["buffer_loading"] and status["clock"]["state"]=="playing"
            # Same in-flight page, no duplicate download.
            switched=client.post(url+"/command",json={"action":"timeframe","timeframe":"5m"})
            assert switched.status_code==200,switched.text
            assert switched.json()["clock"]["state"]=="playing"
            failed=client.post(url+"/command",json={"action":"timeframe","timeframe":"1h"})
            assert failed.status_code==502
            status=client.get(url).json()["state"]
            assert status["clock"]["state"]=="playing" and status["timeframe"]=="5m"
            assert status["buffer_loading"]
            assert len([c for c in calls if c[0]>=first_end])==1
            paused=client.post(url+"/command",json={"action":"pause"})
            assert paused.status_code==200 and paused.json()["clock"]["state"]=="paused"
        finally:
            release.set()
        # Verify the completed page is installed without taking a new session.
        import time
        for _ in range(100):
            status=client.get(url).json()["state"]
            if datetime.fromisoformat(status["buffered_until"])>first_end:
                break
            time.sleep(.02)
        assert datetime.fromisoformat(status["buffered_until"])>first_end
        assert status["clock"]["state"]=="paused"
        client.delete(url)
