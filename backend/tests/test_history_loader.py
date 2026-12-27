import asyncio
from datetime import UTC, datetime, timedelta

from app.cache.candles import CandleCache
from app.market_data.loader import HistoryLoader, windows
from app.models.market import Candle, Exchange, Timeframe


def candle(start):
    return Candle(open_time=start, close_time=start + timedelta(minutes=1),
                  open=1, high=2, low=1, close=2, volume=10)


class FakeProvider:
    def __init__(self):
        self.calls = 0

    async def get_candles(self, market, symbol, timeframe, start, end):
        self.calls += 1
        await asyncio.sleep(0)
        return [candle(start), candle(start + timedelta(minutes=1))]


def test_cache_overlap_and_concurrent_requests():
    async def run():
        provider = FakeProvider()
        cache = CandleCache()
        loader = HistoryLoader(cache)
        start = datetime(2024, 1, 1, tzinfo=UTC)
        args = (provider, Exchange.BYBIT, "linear", "BTCUSDT", Timeframe.M1)
        end = start + timedelta(minutes=2)
        first, second = await asyncio.gather(
            loader.load(*args, start, end), loader.load(*args, start, end),
        )
        assert first == second
        assert len(first) == 2
        assert provider.calls == 1
        subset = await loader.load(*args, start + timedelta(minutes=1), end)
        assert subset == first[1:]
        assert provider.calls == 1
        assert cache.stats()["candles"] == 2
        loader.clear()
        assert cache.stats()["entries"] == 0
        await loader.load(*args, start, end)
        assert provider.calls == 2

    asyncio.run(run())


def test_cache_lru():
    cache = CandleCache(max_candles=2, max_entries=2)
    row = candle(datetime(2024, 1, 1, tzinfo=UTC))
    cache.put("a", (row,))
    cache.put("b", (row,))
    assert cache.get("a") == (row,)
    cache.put("c", (row,))
    assert cache.get("b") is None
    assert cache.stats()["evictions"] == 1


def test_moex_month_boundaries():
    start = datetime(2024, 1, 15, tzinfo=UTC)
    end = datetime(2024, 3, 2, tzinfo=UTC)
    chunks = list(windows(Exchange.MOEX, Timeframe.MONTH, start, end))
    assert len(chunks) == 3
    assert chunks[0][0] == datetime(2023, 12, 31, 21, tzinfo=UTC)
    assert chunks[0][1] == chunks[1][0]
    assert chunks[1][1] == chunks[2][0]
