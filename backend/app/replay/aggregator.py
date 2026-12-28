"""Calendar-aligned replay candles built only from available minute bars."""
from collections import deque
from collections.abc import Iterable
from itertools import islice
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

from app.models.market import Candle, Exchange, Timeframe
from app.replay.clock import utc

MINUTES = {
    Timeframe.M1: 1, Timeframe.M5: 5, Timeframe.M15: 15,
    Timeframe.M30: 30, Timeframe.H1: 60, Timeframe.H4: 240,
}


def bucket_bounds(value: datetime, exchange: Exchange,
                  timeframe: Timeframe) -> tuple[datetime, datetime]:
    zone = ZoneInfo("Europe/Moscow") if exchange == Exchange.MOEX else UTC
    local = utc(value).astimezone(zone)
    midnight = local.replace(hour=0, minute=0, second=0, microsecond=0)
    if timeframe == Timeframe.S30:
        start = local.replace(second=local.second // 30 * 30, microsecond=0)
        end = start + timedelta(seconds=30)
    elif timeframe in MINUTES:
        interval = MINUTES[timeframe]
        minute = local.hour * 60 + local.minute
        start = midnight + timedelta(minutes=minute // interval * interval)
        end = start + timedelta(minutes=interval)
    elif timeframe == Timeframe.D1:
        start, end = midnight, midnight + timedelta(days=1)
    elif timeframe == Timeframe.W1:
        start = midnight - timedelta(days=midnight.weekday())
        end = start + timedelta(days=7)
    else:
        start = midnight.replace(day=1)
        end = start.replace(year=start.year + (start.month == 12),
                            month=start.month % 12 + 1)
    return start.astimezone(UTC), end.astimezone(UTC)


@dataclass(frozen=True, slots=True)
class ReplayBar:
    candle: Candle
    available_at: datetime
    closed: bool


class TimeframeAggregator:
    """Single instrument, ordered nonoverlapping minute bars.

    No synthetic bars for gaps. Calendar boundaries are provisional for MOEX
    until exchange session calendars are implemented.
    """

    def __init__(self, exchange: Exchange, timeframe: Timeframe,
                 base_seconds: int = 60, max_bars: int | None = None):
        self.base_seconds = base_seconds
        self.exchange = exchange
        self.timeframe = timeframe
        if max_bars is not None and max_bars < 1:
            raise ValueError("Expected positive bar limit")
        self._bars: deque[ReplayBar] = deque(maxlen=max_bars)
        self._last_close: datetime | None = None

    def seed(self, bars: Iterable[ReplayBar], as_of: datetime):
        """Install pre-start native chart bars without ingesting them as base data."""
        as_of = utc(as_of)
        if self._bars or self._last_close is not None:
            raise ValueError("Cannot seed a populated aggregator")
        previous = None
        for bar in bars:
            row=bar.candle
            start,end=bucket_bounds(row.open_time,self.exchange,self.timeframe)
            if (row.open_time!=start or row.close_time!=end or not start<bar.available_at<=min(end,as_of)
                    or bar.closed!=(end<=as_of) or (previous and previous.candle.close_time>start)):
                raise ValueError("Invalid pre-start chart context")
            self._bars.append(bar)
            previous=bar
        self._last_close=as_of

    def ingest(self, minute: Candle, as_of: datetime) -> ReplayBar:
        as_of = utc(as_of)
        if minute.close_time > as_of:
            raise ValueError("Future minute candle")
        if (minute.close_time - minute.open_time != timedelta(seconds=self.base_seconds)
                or minute.open_time.second % self.base_seconds or minute.open_time.microsecond):
            raise ValueError("Expected aligned base candle")
        if self._last_close is not None and minute.open_time < self._last_close:
            raise ValueError("Overlapping or unordered minute candle")
        start, end = bucket_bounds(minute.open_time, self.exchange, self.timeframe)
        if minute.close_time > end:
            raise ValueError("Minute crosses target boundary")
        previous = self._bars[-1] if self._bars else None
        if previous and previous.candle.open_time == start:
            old = previous.candle
            candle = Candle(open_time=start, close_time=end, open=old.open,
                            high=max(old.high, minute.high), low=min(old.low, minute.low),
                            close=minute.close, volume=old.volume + minute.volume)
        else:
            candle = Candle(open_time=start, close_time=end, open=minute.open,
                            high=minute.high, low=minute.low, close=minute.close,
                            volume=minute.volume)
        bar = ReplayBar(candle, minute.close_time, end <= minute.close_time)
        if previous and previous.candle.open_time == start:
            self._bars[-1] = bar
        else:
            if previous and not previous.closed:
                self._bars[-1] = ReplayBar(previous.candle, previous.available_at, True)
            self._bars.append(bar)
        self._last_close = minute.close_time
        return bar

    def snapshot(self, as_of: datetime, limit: int | None = None) -> tuple[ReplayBar, ...]:
        as_of = utc(as_of)
        if self._last_close is not None and as_of < self._last_close:
            raise ValueError("Cannot inspect past state; rebuild aggregator")
        bars = self._bars if limit is None else islice(self._bars, max(0, len(self._bars)-limit), None)
        return tuple(ReplayBar(bar.candle, bar.available_at,
                               bar.candle.close_time <= as_of) for bar in bars)
