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
