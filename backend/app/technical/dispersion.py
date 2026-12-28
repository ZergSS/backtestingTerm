"""Stable bounded rolling dispersion, Bollinger Bands and log volatility."""
from collections import deque
from collections.abc import Iterable
from dataclasses import dataclass
from math import isfinite, log, sqrt

from app.technical.series import REBASE_INTERVAL, Value, _lost_precision, _sum, finite, validate_period


@dataclass(frozen=True, slots=True)
class RollingStatsValue:
    mean: float
    stddev: float


class RollingStats:
    """Population standard deviation using moments relative to a moving origin."""
    def __init__(self, period: int):
        self.period = validate_period(period)
        self._window: deque[float] = deque(maxlen=self.period)
        self._origin: Value = None
        self._total = 0.0
        self._squares = 0.0
        self._steps = 0

    def _rebase(self):
        # Center near the current mean, avoiding subtraction of two large price squares.
        self._origin = _sum(self._window)/self.period
        self._total = _sum(value-self._origin for value in self._window)
        self._squares = _sum((value-self._origin)*(value-self._origin) for value in self._window)

    def update(self, value: float) -> RollingStatsValue | None:
        value = finite(value)
        if self.period == 1:
            return RollingStatsValue(value, 0.0)
        if self._origin is None:
            self._origin = value
        delta = finite(value-self._origin)
        square = finite(delta*delta)
        full = len(self._window) == self.period
        old_delta = self._window[0]-self._origin if full else 0.0
        previous_squares = self._squares
        old_square = old_delta*old_delta
        self._total += delta-old_delta
        self._squares += square-old_square
        self._window.append(value)
        self._steps += 1
        if len(self._window) < self.period:
            return None
        mean_delta = self._total/self.period
        mean_square = self._squares/self.period
        variance = mean_square-mean_delta*mean_delta
        scale = max(abs(mean_square), mean_delta*mean_delta)
        if (not full or self._steps % REBASE_INTERVAL == 0 or not isfinite(variance)
                or variance < 0 or (scale > 0 and variance < scale*1e-8)
                or _lost_precision(self._squares, previous_squares, old_square, square)):
            self._rebase()
            mean_delta = self._total/self.period
            variance = self._squares/self.period-mean_delta*mean_delta
        return RollingStatsValue(finite(self._origin+mean_delta),
                                 finite(sqrt(max(0.0, finite(variance)))))


@dataclass(frozen=True, slots=True)
class BollingerValue:
    basis: Value = None
    upper: Value = None
    lower: Value = None
    stddev: Value = None


class BollingerBands:
    """SMA basis and +/- multiplier times population standard deviation."""
    def __init__(self, period: int = 20, multiplier: float = 2.0):
        self.period = validate_period(period)
        self.multiplier = finite(multiplier)
        if self.multiplier < 0:
            raise ValueError("Bollinger multiplier must be nonnegative")
        self._stats = RollingStats(period)

    def update(self, close: float) -> BollingerValue:
        point = self._stats.update(close)
        if point is None:
            return BollingerValue()
        width = finite(self.multiplier*point.stddev)
        return BollingerValue(point.mean, finite(point.mean+width),
                              finite(point.mean-width), point.stddev)


def bollinger(values: Iterable[float], period: int = 20,
              multiplier: float = 2.0) -> list[BollingerValue]:
    state = BollingerBands(period, multiplier)
    return [state.update(value) for value in values]


class LogVolatility:
    """Population stddev of N log returns, percent, not annualized."""
    def __init__(self, period: int = 20):
        self.period = validate_period(period)
        self._prev: Value = None
        self._stats = RollingStats(period)

    def update(self, close: float) -> Value:
        close = finite(close)
        if close <= 0:
            raise ValueError("Log volatility requires positive close prices")
        previous = self._prev
        if previous is None:
            self._prev = close
            return None
        ratio = close/previous
        change = log(ratio) if ratio > 0 and isfinite(ratio) else log(close)-log(previous)
        self._prev = close
        point = self._stats.update(change)
        return None if point is None else finite(point.stddev*100)


def log_volatility(values: Iterable[float], period: int = 20) -> list[Value]:
    state = LogVolatility(period)
    return [state.update(value) for value in values]
