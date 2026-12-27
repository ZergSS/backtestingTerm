"""Replay time independent of wall-clock changes and UI refresh frequency."""
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from math import isfinite
from time import monotonic


class ClockState(StrEnum):
    PAUSED = "paused"
    PLAYING = "playing"
    STOPPED = "stopped"
    FINISHED = "finished"


def utc(value: datetime) -> datetime:
    if value.utcoffset() is None:
        raise ValueError("Expected timezone-aware datetime")
    return value.astimezone(UTC)


@dataclass(frozen=True, slots=True)
class ClockSnapshot:
    start: datetime
    end: datetime
    current: datetime
    speed: float
    state: ClockState


class VirtualClock:
    """Single-owner clock. Consumers must process all events up to current time."""

    def __init__(
        self, start: datetime, end: datetime, speed: float = 1.0,
        source: Callable[[], float] = monotonic,
    ):
        self.start, self.end = utc(start), utc(end)
        if self.start >= self.end:
            raise ValueError("Expected start < end")
        self._source = source
        self._speed = self._validate_speed(speed)
        self._position = self.start
        self._anchor = source()
        self._state = ClockState.PAUSED

    @staticmethod
    def _validate_speed(speed: float) -> float:
        if not isfinite(speed) or not 0.1 <= speed <= 3600:
            raise ValueError("Speed must be between 0.1 and 3600")
        return float(speed)

    def _sample(self, now: float) -> datetime:
        if self._state == ClockState.PLAYING:
            seconds = max(0.0, now - self._anchor) * self._speed
            remaining = (self.end - self._position).total_seconds()
            if seconds >= remaining:
                self._position = self.end
                self._state = ClockState.FINISHED
            else:
                return self._position + timedelta(seconds=seconds)
        return self._position

    def snapshot(self) -> ClockSnapshot:
        current = self._sample(self._source())
        return ClockSnapshot(self.start, self.end, current, self._speed, self._state)

    def play(self) -> ClockSnapshot:
        now = self._source()
        self._position = self._sample(now)
        self._anchor = now
        if self._position < self.end:
            self._state = ClockState.PLAYING
        else:
            self._state = ClockState.FINISHED
        return self.snapshot()

    def pause(self) -> ClockSnapshot:
        self._position = self._sample(self._source())
        if self._state != ClockState.FINISHED:
            self._state = ClockState.PAUSED
        return self.snapshot()

    def stop(self) -> ClockSnapshot:
        self._position = self.start
        self._anchor = self._source()
        self._state = ClockState.STOPPED
        return self.snapshot()

    def set_speed(self, speed: float) -> ClockSnapshot:
        speed = self._validate_speed(speed)
        now = self._source()
        self._position = self._sample(now)
        self._anchor = now
        self._speed = speed
        return self.snapshot()

    def seek(self, position: datetime) -> ClockSnapshot:
        """Explicit seek pauses; engine must rebuild event/strategy state separately."""
        position = utc(position)
        if not self.start <= position <= self.end:
            raise ValueError("Position outside replay interval")
        self._position = position
        self._anchor = self._source()
        self._state = ClockState.FINISHED if position == self.end else ClockState.PAUSED
        return self.snapshot()

    def step(self, delta: timedelta = timedelta(minutes=1)) -> ClockSnapshot:
        """Advance while paused, not by sleeping. Clamp to the session end."""
        if delta <= timedelta(0):
            raise ValueError("Step must be positive")
        snapshot = self.snapshot()
        if snapshot.state == ClockState.PLAYING:
            raise RuntimeError("Pause before stepping")
        return self.seek(snapshot.current + min(delta, self.end - snapshot.current))
