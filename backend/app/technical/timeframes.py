"""Closed higher-timeframe observations for streaming strategy calculations."""
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Generic, TypeVar

from app.models.market import Candle, Exchange, Timeframe
from app.replay.aggregator import bucket_bounds
from app.replay.clock import utc

T = TypeVar("T")


def calendar_day_key(exchange: Exchange, timestamp: datetime) -> datetime:
    """UTC start of the exchange-local calendar day (not a trading-session calendar).

    Suitable for explicit day-anchored VWAP; MOEX night sessions and special
    schedules are not inferred from calendar dates.
    """
    return bucket_bounds(timestamp, Exchange(exchange), Timeframe.D1)[0]


@dataclass(frozen=True, slots=True)
class ClosedTimeframeBar:
    candle: Candle
    available_at: datetime
    observed_bars: int
    expected_bars: int

    @property
    def full_coverage(self) -> bool:
        return self.observed_bars == self.expected_bars


class ClosedTimeframeStream:
    """Only emit elapsed calendar buckets, using ordered closed 30s/1m inputs.

    No synthetic gap bars. A calendar-closed bucket may have sparse observations
    (e.g. MOEX trading breaks). Set require_full_coverage=True to omit such buckets.
    Caller must supply all known candles before advancing the coverage clock.
    No late revisions; rebuild on rewind or instrument/timeframe changes.
    """
    def __init__(self, exchange: Exchange, timeframe: Timeframe,
                 base_seconds: int = 60, *, require_full_coverage: bool = False):
        if type(base_seconds) is not int or base_seconds not in (30, 60):
            raise ValueError("Expected 30s or 1m base interval")
        self.exchange = Exchange(exchange)
        self.timeframe = Timeframe(timeframe)
        if self.timeframe == Timeframe.S30 and base_seconds != 30:
            raise ValueError("Target timeframe cannot be smaller than base")
        self.base_seconds = base_seconds
        self.require_full_coverage = require_full_coverage
        self._pending: Candle | None = None
        self._count = 0
        self._watermark: datetime | None = None
        self._last_close: datetime | None = None

    def _finish(self, as_of: datetime) -> tuple[ClosedTimeframeBar, ...]:
        pending = self._pending
        if pending is None or pending.close_time > as_of:
            return ()
        expected = int((pending.close_time-pending.open_time).total_seconds())//self.base_seconds
        result = ClosedTimeframeBar(pending, as_of, self._count, expected)
        self._pending, self._count = None, 0
        return (result,) if result.full_coverage or not self.require_full_coverage else ()

    def advance(self, as_of: datetime) -> tuple[ClosedTimeframeBar, ...]:
        """Advance verified coverage without fabricating a candle."""
        as_of = utc(as_of)
        if self._watermark is not None and as_of < self._watermark:
            raise ValueError("Cannot rewind closed timeframe state; rebuild")
        self._watermark = as_of
        return self._finish(as_of)

    def ingest(self, candle: Candle, as_of: datetime | None = None) -> tuple[ClosedTimeframeBar, ...]:
        as_of = utc(candle.close_time if as_of is None else as_of)
        opened, closed = utc(candle.open_time), utc(candle.close_time)
        if closed > as_of:
            raise ValueError("Future base candle")
        if (closed-opened != timedelta(seconds=self.base_seconds)
                or opened.second % self.base_seconds or opened.microsecond):
            raise ValueError("Expected aligned base candle")
        if self._last_close is not None and opened < self._last_close:
            raise ValueError("Duplicate, overlapping or unordered base candle")
        if self._watermark is not None and closed <= self._watermark:
            raise ValueError("Late candle behind coverage watermark; rebuild")
        if self._watermark is not None and as_of < self._watermark:
            raise ValueError("Cannot rewind closed timeframe state; rebuild")
        start, end = bucket_bounds(opened, self.exchange, self.timeframe)
        if closed > end:
            raise ValueError("Base candle crosses target boundary")
        old = self._pending
        same = old is not None and old.open_time == start
        combined = Candle(
            open_time=start, close_time=end, open=old.open if same else candle.open,
            high=max(old.high, candle.high) if same else candle.high,
            low=min(old.low, candle.low) if same else candle.low,
            close=candle.close, volume=old.volume+candle.volume if same else candle.volume,
        )
        result = self._finish(as_of) if not same else ()
        self._pending = combined
        self._count += 1
        self._last_close = closed
        self._watermark = as_of
        return result+self._finish(as_of)


@dataclass(frozen=True, slots=True)
class TimeframeValue(Generic[T]):
    bar: ClosedTimeframeBar
    value: T


class TimeframeIndicator(Generic[T]):
    """Feed an independent indicator exclusively from closed target buckets."""
    def __init__(self, stream: ClosedTimeframeStream, update: Callable[[Candle], T]):
        self.stream = stream
        self._update = update

    def _consume(self, bars: Iterable[ClosedTimeframeBar]) -> tuple[TimeframeValue[T], ...]:
        return tuple(TimeframeValue(bar, self._update(bar.candle)) for bar in bars)

    def ingest(self, candle: Candle, as_of: datetime | None = None) -> tuple[TimeframeValue[T], ...]:
        return self._consume(self.stream.ingest(candle, as_of))

    def advance(self, as_of: datetime) -> tuple[TimeframeValue[T], ...]:
        return self._consume(self.stream.advance(as_of))
