"""Volume indicators; session grouping is explicitly supplied by the caller."""
from collections.abc import Callable, Hashable, Iterable
from typing import Protocol

from app.technical.momentum import PriceBar, validate_price_bar
from app.technical.series import SMA, Value, finite, validate_period


class VolumeBar(PriceBar, Protocol):
    volume: float


def validate_volume(value: float) -> float:
    value = finite(value)
    if value < 0:
        raise ValueError("Volume must be nonnegative")
    return value


class Volume:
    """Observed volume, in the units provided by the market data source."""
    def update(self, value: float) -> float:
        return validate_volume(value)


def volume(values: Iterable[float]) -> list[float]:
    state = Volume()
    return [state.update(value) for value in values]


class RVOL:
    """Current volume divided by the mean of the previous N observations."""
    def __init__(self, period: int = 20):
        self.period = validate_period(period)
        self._average = SMA(period)
        self._previous_mean: Value = None

    def update(self, value: float) -> Value:
        value = validate_volume(value)
        mean = self._previous_mean
        self._previous_mean = self._average.update(value)
        return finite(value/mean) if mean is not None and mean > 0 else None


def rvol(values: Iterable[float], period: int = 20) -> list[Value]:
    state = RVOL(period)
    return [state.update(value) for value in values]


class VWAP:
    """Cumulative volume-weighted typical price; reset when session key changes.

    A None key deliberately means a single anchor from stream start; callers
    must explicitly provide the exchange/session policy for session VWAP.
    """
    def __init__(self):
        self._session: Hashable | None = None
        self._volume = 0.0
        self._value: Value = None

    def update(self, high: float, low: float, close: float, volume: float,
               *, session: Hashable | None = None) -> Value:
        high, low, close = validate_price_bar(high, low, close)
        volume = validate_volume(volume)
        price = finite(high/3+low/3+close/3)
        if session != self._session:
            self._session = session
            self._volume = 0.0
            self._value = None
        if volume == 0:
            return self._value
        total = finite(self._volume+volume)
        if self._value is None:
            self._value = price
        else:
            # Weighted-mean recurrence avoids accumulating a potentially huge price*volume.
            self._value = finite((self._volume/total)*self._value+(volume/total)*price)
        self._volume = total
        return self._value


def vwap(bars: Iterable[VolumeBar],
         session_key: Callable[[VolumeBar], Hashable | None] | None = None) -> list[Value]:
    state = VWAP()
    return [state.update(bar.high, bar.low, bar.close, bar.volume,
                         session=session_key(bar) if session_key else None) for bar in bars]


class OpenVolumeBar(VolumeBar, Protocol):
    open: float


class VolumeDeltaEstimate:
    """OHLCV proxy, not aggressor-side trade volume.

    Signed volume weighted by candle body / full range. A doji or zero-range
    candle contributes zero. The result is in the source volume units.
    """
    def update(self, open: float, high: float, low: float, close: float,
               volume: float) -> float:
        high, low, close = validate_price_bar(high, low, close)
        open = finite(open)
        volume = validate_volume(volume)
        if not low <= open <= high:
            raise ValueError("Invalid OHLC data")
        if high == low or volume == 0:
            return 0.0
        ratio = finite(finite(close-open)/finite(high-low))
        return finite(volume*max(-1.0, min(1.0, ratio)))


class CumulativeDeltaEstimate:
    """Sum the OHLCV proxy from first supplied bar (or explicit session key)."""
    def __init__(self):
        self._session: Hashable | None = None
        self._total = 0.0
        self._delta = VolumeDeltaEstimate()

    def update(self, open: float, high: float, low: float, close: float,
               volume: float, *, session: Hashable | None = None) -> float:
        delta = self._delta.update(open, high, low, close, volume)
        total = finite((self._total if session == self._session else 0.0)+delta)
        self._session, self._total = session, total
        return total


def volume_delta_estimate(bars: Iterable[OpenVolumeBar]) -> list[float]:
    state = VolumeDeltaEstimate()
    return [state.update(b.open, b.high, b.low, b.close, b.volume) for b in bars]


def cumulative_delta_estimate(bars: Iterable[OpenVolumeBar],
                              session_key: Callable[[OpenVolumeBar], Hashable | None] | None = None) -> list[float]:
    state = CumulativeDeltaEstimate()
    return [state.update(b.open, b.high, b.low, b.close, b.volume,
                         session=session_key(b) if session_key else None) for b in bars]
