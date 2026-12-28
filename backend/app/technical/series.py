"""Streaming moving averages and batch adapters with aligned warm-up values."""
from collections import deque
from collections.abc import Iterable
from math import fsum, isfinite
from typing import Protocol

Value = float | None
REBASE_INTERVAL = 1024


def validate_period(period: int) -> int:
    if isinstance(period, bool) or not isinstance(period, int) or period < 1:
        raise ValueError("Indicator period must be a positive integer")
    return period


def finite(value: float) -> float:
    try:
        value = float(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError("Indicator input must be finite") from exc
    if not isfinite(value):
        raise ValueError("Indicator input or result must be finite")
    return value


def _sum(values: Iterable[float]) -> float:
    try:
        return finite(fsum(values))
    except OverflowError as exc:
        raise ValueError("Indicator sum exceeds finite range") from exc


def _lost_precision(result: float, *terms: float) -> bool:
    # A heavily cancelling rolling update can lose small window components.
    # Recompute from the actual window rather than propagate this error.
    scale = max(abs(t) for t in terms)
    return not isfinite(result) or (scale > 0 and abs(result) < scale*1e-8)


class ScalarIndicator(Protocol):
    def update(self, value: float) -> Value: ...


class SMA:
    """Simple moving average of the most recent period observations."""
    def __init__(self, period: int):
        self.period = validate_period(period)
        self._window: deque[float] = deque(maxlen=period)
        self._total = 0.0
        self._steps = 0

    def update(self, value: float) -> Value:
        value = finite(value)
        if self.period == 1:
            return value
        oldest = self._window[0] if len(self._window) == self.period else 0.0
        self._window.append(value)
        self._steps += 1
        previous = self._total
        self._total += value-oldest
        if len(self._window) < self.period:
            return None
        # Rebase from the bounded window to limit accumulated round-off.
        if (self._steps == self.period or self._steps % REBASE_INTERVAL == 0
                or _lost_precision(self._total, previous, oldest, value)):
            self._total = _sum(self._window)
        return finite(self._total/self.period)


class WMA:
    """Linearly weighted average, oldest weight 1, newest weight period."""
    def __init__(self, period: int):
        self.period = validate_period(period)
        self._window: deque[float] = deque(maxlen=period)
        self._total = 0.0
        self._weighted = 0.0
        self._denominator = period*(period+1)/2
        self._steps = 0

    def update(self, value: float) -> Value:
        value = finite(value)
        if self.period == 1:
            return value
        full = len(self._window) == self.period
        previous_total, previous_weighted = self._total, self._weighted
        oldest = self._window[0] if full else 0.0
        if full:
            self._weighted += self.period*value-self._total
            self._total += value-oldest
        self._window.append(value)
        self._steps += 1
        if len(self._window) < self.period:
            return None
        if (not full or self._steps % REBASE_INTERVAL == 0
                or _lost_precision(self._total, previous_total, oldest, value)
                or _lost_precision(self._weighted, previous_weighted, previous_total,
                                   self.period*value)):
            self._total = _sum(self._window)
            self._weighted = _sum(i*x for i,x in enumerate(self._window, 1))
        return finite(self._weighted/self._denominator)


class _Smoothed:
    """Seed with a simple average of period observations, then recurse."""
    def __init__(self, period: int, alpha: float):
        self.period = validate_period(period)
        self._alpha = alpha
        self._seed: list[float] = []
        self._value: Value = None

    def update(self, value: float) -> Value:
        value = finite(value)
        if self._value is None:
            self._seed.append(value)
            if len(self._seed) < self.period:
                return None
            self._value = finite(_sum(self._seed)/self.period)
            self._seed.clear()
        else:
            self._value = finite(self._next(value))
        return self._value

    def _next(self, value: float) -> float:
        return (1-self._alpha)*self._value + self._alpha*value


class EMA(_Smoothed):
    """Exponential moving average, alpha=2/(period+1), SMA seed."""
    def __init__(self, period: int):
        period = validate_period(period)
        super().__init__(period, 2/(period+1))


class RMA(_Smoothed):
    """Wilder moving average, alpha=1/period, SMA seed."""
    def __init__(self, period: int):
        period = validate_period(period)
        super().__init__(period, 1/period)

    def _next(self, value: float) -> float:
        # Keep the existing screener's Wilder recurrence.
        return (self._value*(self.period-1)+value)/self.period


def apply_series(indicator: ScalarIndicator, values: Iterable[float]) -> list[Value]:
    """One result per observation. None means insufficient history, never zero."""
    return [indicator.update(value) for value in values]


def sma(values: Iterable[float], period: int) -> list[Value]:
    return apply_series(SMA(period), values)


def ema(values: Iterable[float], period: int) -> list[Value]:
    return apply_series(EMA(period), values)


def wma(values: Iterable[float], period: int) -> list[Value]:
    return apply_series(WMA(period), values)


def rma(values: Iterable[float], period: int) -> list[Value]:
    return apply_series(RMA(period), values)
