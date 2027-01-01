from datetime import datetime
from typing import Protocol

from pydantic import BaseModel

from app.models.market import Candle, Exchange, Timeframe


class ProviderError(RuntimeError):
    pass


class CandleBatch(list[Candle]):
    """List-compatible normalized response with observed identical duplicates."""
    def __init__(self, rows=(), *, duplicate_count=0):
        super().__init__(rows)
        self.duplicate_count = duplicate_count


def merge_candle(rows: dict, candle: Candle) -> int:
    """Never allow a later provider page to silently replace conflicting OHLCV."""
    existing = rows.get(candle.open_time)
    if existing is None:
        rows[candle.open_time] = candle
        return 0
    if existing != candle:
        raise ProviderError(f"Conflicting duplicate candle at {candle.open_time.isoformat()}")
    return 1


class Instrument(BaseModel):
    exchange: Exchange
    market: str
    symbol: str
    base_currency: str
    quote_currency: str
    tick_size: float | None = None


class MarketDataProvider(Protocol):
    async def get_instruments(self, market: str) -> list[Instrument]: ...

    async def get_candles(
        self, market: str, symbol: str, timeframe: Timeframe,
        start: datetime, end: datetime,
    ) -> list[Candle]:
        """Return closed candles fully contained in [start, end), ascending by time."""
        ...
