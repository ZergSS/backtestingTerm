from datetime import datetime
from typing import Protocol

from pydantic import BaseModel

from app.models.market import Candle, Exchange, Timeframe


class ProviderError(RuntimeError):
    pass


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
