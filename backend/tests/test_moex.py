import asyncio
from datetime import UTC, datetime

import httpx

from app.models.market import Timeframe
from app.providers.moex import MoexProvider


def test_moex_aggregation():
    async def run():
        columns = ["begin", "end", "open", "high", "low", "close", "volume"]
        rows = [
            ["2025-12-01 10:00:00", "2025-12-01 10:00:59", 100, 103, 99, 102, 10],
            ["2025-12-01 10:01:00", "2025-12-01 10:01:59", 102, 105, 101, 104, 20],
            ["2025-12-01 10:02:00", "2025-12-01 10:02:59", 104, 104, 98, 99, 30],
            ["2025-12-01 10:03:00", "2025-12-01 10:03:59", 99, 102, 97, 101, 40],
            ["2025-12-01 10:04:00", "2025-12-01 10:04:59", 101, 106, 100, 105, 50],
        ]

        def handler(request):
            assert request.url.params["interval"] == "1"
            offset = int(request.url.params["start"])
            return httpx.Response(200, json={
                "candles": {"columns": columns, "data": rows[offset:offset + 2]}
            })

        async with httpx.AsyncClient(
            base_url="https://iss.moex.com", transport=httpx.MockTransport(handler)
        ) as client:
            candles = await MoexProvider(client).get_candles(
                "shares", "SBER", Timeframe.M5,
                datetime(2025, 12, 1, 7, tzinfo=UTC),
                datetime(2025, 12, 1, 7, 5, tzinfo=UTC),
            )
        assert len(candles) == 1
        candle = candles[0]
        assert (candle.open, candle.high, candle.low, candle.close, candle.volume) == (
            100, 106, 97, 105, 150
        )
        assert candle.open_time == datetime(2025, 12, 1, 7, tzinfo=UTC)

    asyncio.run(run())
