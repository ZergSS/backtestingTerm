"""Load canonical UTC windows; filter only after merging closed candles."""
import asyncio
from datetime import UTC, datetime, timedelta

from app.cache.candles import CandleCache
from app.models.market import Candle, Exchange, Timeframe
from app.providers.base import MarketDataProvider, ProviderError

# Whole calendar months for daily/weekly/monthly data; week buckets for
# intraday data. MOEX aggregated intervals align at Moscow midnight,
# so use a fixed UTC+3 offset for all its chunk boundaries.
INTRADAY = {Timeframe.M1, Timeframe.M5, Timeframe.M15, Timeframe.M30,
            Timeframe.H1, Timeframe.H4}


def windows(exchange: Exchange, timeframe: Timeframe,
            start: datetime, end: datetime):
    offset = timedelta(hours=3) if exchange == Exchange.MOEX else timedelta()
    local = start + offset
    # Monday boundaries preserve weekly candles. Month candles use month boundaries.
    if timeframe == Timeframe.S30:
        cursor = local.replace(hour=0, minute=0, second=0, microsecond=0)
    elif timeframe == Timeframe.MONTH:
        cursor = local.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    else:
        cursor = local.replace(hour=0, minute=0, second=0, microsecond=0)
        cursor -= timedelta(days=cursor.weekday())
    while cursor - offset < end:
        if timeframe == Timeframe.S30:
            next_cursor = cursor + timedelta(days=1)
        elif timeframe == Timeframe.MONTH:
            next_cursor = cursor.replace(year=cursor.year + (cursor.month == 12),
                                         month=cursor.month % 12 + 1)
        else:
            next_cursor = cursor + timedelta(days=7 if timeframe in INTRADAY else 28)
        yield cursor - offset, next_cursor - offset
        cursor = next_cursor


class HistoryLoader:
    def __init__(self, cache: CandleCache, concurrency: int = 2, disk=None):
        self.cache = cache
        self.disk = disk
        self.limits = {exchange: asyncio.Semaphore(concurrency) for exchange in Exchange}
        self.locks = {}
        self.generation = 0

    async def _chunk(self, provider, key, closed, now):
        cached = self.cache.get(key)
        if cached is not None:
            return cached
        # Refcounted lock avoids unbounded accumulation of completed keys.
        lock, users = self.locks.get(key, (asyncio.Lock(), 0))
        self.locks[key] = (lock, users + 1)
        try:
            async with lock:
                cached = self.cache.get(key)
                if cached is not None:
                    return cached
                if closed and self.disk is not None:
                    cached = self.disk.get(key)
                    if cached is not None:
                        self.cache.put(key, cached)
                        return cached
                exchange, market, symbol, timeframe, begin, end = key
                generation = self.generation
                async with self.limits[exchange]:
                    rows = await provider.get_candles(market, symbol, timeframe,
                                                       begin, min(end, now))
                unique = {}
                for row in rows:
                    if not begin <= row.open_time < row.close_time <= min(end, now):
                        raise ProviderError("Provider returned candle outside requested window")
                    if row.open_time in unique and unique[row.open_time] != row:
                        raise ProviderError("Conflicting duplicate candle")
                    unique[row.open_time] = row
                result = tuple(unique[t] for t in sorted(unique))
                if closed and generation == self.generation:
                    self.cache.put(key, result)
                    if self.disk is not None:
                        self.disk.put(key, result)
                return result
        finally:
            _, users = self.locks[key]
            if users == 1:
                del self.locks[key]
            else:
                self.locks[key] = (lock, users - 1)

    def clear(self):
        self.generation += 1
        self.cache.clear()
        if self.disk is not None:
            self.disk.clear()

    async def load(self, provider: MarketDataProvider, exchange: Exchange,
                   market: str, symbol: str, timeframe: Timeframe,
                   start: datetime, end: datetime) -> list[Candle]:
        if start.utcoffset() is None or end.utcoffset() is None or start >= end:
            raise ValueError("Expected timezone-aware start < end")
        if not symbol.strip():
            raise ValueError("Empty symbol")
        start, end = start.astimezone(UTC), end.astimezone(UTC)
        now = datetime.now(UTC)
        end = min(end, now)
        if end <= start:
            return []
        result = []
        # Sequential chunks per request; semaphore bounds concurrent requests
        # across clients. Only completed historical windows are cached.
        for begin, finish in windows(exchange, timeframe, start, end):
            key = (exchange, market, symbol.strip().upper(), timeframe, begin, finish)
            rows = await self._chunk(provider, key, finish <= now, now)
            result.extend(row for row in rows
                          if start <= row.open_time and row.close_time <= end)
        return result
