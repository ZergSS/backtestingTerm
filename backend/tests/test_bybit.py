from datetime import UTC, datetime
import asyncio

import httpx

from app.models.market import Timeframe
from app.providers.bybit import BybitProvider, candle_end


def test_month_boundary():
    assert candle_end(datetime(2024, 12, 1, tzinfo=UTC), Timeframe.MONTH) == datetime(
        2025, 1, 1, tzinfo=UTC
    )


def test_closed_candles_sorted():
    async def run():
        def handler(request):
            assert request.url.params["interval"] == "1"
            return httpx.Response(200, json={"retCode": 0, "result": {"list": [
                ["1704067320000", "2", "3", "1", "2", "10", "20"],
                ["1704067260000", "2", "3", "1", "2", "10", "20"],
                ["1704067200000", "2", "3", "1", "2", "10", "20"],
            ]}})
        async with httpx.AsyncClient(
            base_url="https://api.bybit.com", transport=httpx.MockTransport(handler)
        ) as client:
            candles = await BybitProvider(client).get_candles(
                "linear", "BTCUSDT", Timeframe.M1,
                datetime(2024, 1, 1, tzinfo=UTC),
                datetime(2024, 1, 1, 0, 2, tzinfo=UTC),
            )
        assert len(candles) == 2
        assert candles[0].open_time < candles[1].open_time
        assert candles[-1].close_time == datetime(2024, 1, 1, 0, 2, tzinfo=UTC)
    asyncio.run(run())


def test_history_over_100_pages(monkeypatch):
    from datetime import timedelta

    monkeypatch.setattr("app.providers.bybit.KLINE_PAGE_SIZE", 2)
    start = datetime(2024, 1, 1, tzinfo=UTC)
    end = start + timedelta(minutes=202)
    calls = 0

    async def run():
        def handler(request):
            nonlocal calls
            calls += 1
            upper = int(request.url.params["end"])
            lower = int(request.url.params["start"])
            newest = upper // 60000 * 60000
            rows = [
                [str(ts), "2", "3", "1", "2", "10", "20"]
                for ts in (newest, newest - 60000) if ts >= lower
            ]
            return httpx.Response(200, json={"retCode": 0, "result": {"list": rows}})

        async with httpx.AsyncClient(
            base_url="https://api.bybit.com", transport=httpx.MockTransport(handler)
        ) as client:
            candles = await BybitProvider(client).get_candles(
                "linear", "BTCUSDT", Timeframe.M1, start, end,
            )
        assert len(candles) == 202
        assert candles[0].open_time == start
        assert candles[-1].close_time == end

    asyncio.run(run())
    assert calls == 101
