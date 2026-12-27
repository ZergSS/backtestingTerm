"""In-memory replay core. Input is a fixed, validated minute history."""
from bisect import bisect_right
from dataclasses import dataclass
from datetime import datetime, timedelta
from collections.abc import Iterable

from app.models.market import Candle, Exchange, Timeframe
from app.replay.aggregator import ReplayBar, TimeframeAggregator
from app.replay.clock import ClockSnapshot, VirtualClock


@dataclass(frozen=True, slots=True)
class ReplaySnapshot:
    clock: ClockSnapshot
    timeframe: Timeframe
    bars: tuple[ReplayBar, ...]
    processed_minutes: int


class ReplayEngine:
    """Single-owner engine; never publishes minutes before their close time.

    The caller supplies warmup history before clock.start when desired.
    Missing minutes are not manufactured. Streaming and session persistence
    are separate integration layers.
    """

    def __init__(self, clock: VirtualClock, exchange: Exchange,
                 timeframe: Timeframe, minutes: Iterable[Candle]):
        self.clock = clock
        self.exchange = exchange
        self.timeframe = timeframe
        self._minutes = tuple(sorted(minutes, key=lambda row: row.open_time))
        self._closes = tuple(row.close_time for row in self._minutes)
        previous = None
        for row in self._minutes:
            if (row.close_time - row.open_time != timedelta(minutes=1)
                    or row.open_time.second or row.open_time.microsecond):
                raise ValueError("Expected aligned one-minute history")
            if previous is not None and row.open_time < previous:
                raise ValueError("Duplicate or overlapping minute history")
            previous = row.close_time
        self._cursor = 0
        self._aggregator = TimeframeAggregator(exchange, timeframe)

    def _reset(self):
        self._cursor = 0
        self._aggregator = TimeframeAggregator(self.exchange, self.timeframe)

    def _sync(self, clock: ClockSnapshot) -> ReplaySnapshot:
        target = bisect_right(self._closes, clock.current)
        if target < self._cursor:
            self._reset()
        while self._cursor < target:
            row = self._minutes[self._cursor]
            self._aggregator.ingest(row, row.close_time)
            self._cursor += 1
        return ReplaySnapshot(clock, self.timeframe,
                              self._aggregator.snapshot(clock.current), self._cursor)

    def snapshot(self) -> ReplaySnapshot:
        return self._sync(self.clock.snapshot())

    def play(self) -> ReplaySnapshot:
        return self._sync(self.clock.play())

    def pause(self) -> ReplaySnapshot:
        return self._sync(self.clock.pause())

    def stop(self) -> ReplaySnapshot:
        return self._sync(self.clock.stop())

    def seek(self, position: datetime) -> ReplaySnapshot:
        return self._sync(self.clock.seek(position))

    def step(self, delta: timedelta = timedelta(minutes=1)) -> ReplaySnapshot:
        return self._sync(self.clock.step(delta))

    def set_speed(self, speed: float) -> ReplaySnapshot:
        return self._sync(self.clock.set_speed(speed))

    def set_timeframe(self, timeframe: Timeframe) -> ReplaySnapshot:
        self.timeframe = timeframe
        self._reset()
        return self.snapshot()
