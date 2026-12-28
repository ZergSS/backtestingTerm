"""Causal multi-output trend indicators with independent line warm-up."""
from collections.abc import Iterable
from dataclasses import dataclass

from app.technical.momentum import PriceBar, true_range, validate_price_bar
from app.technical.series import EMA, RMA, Value, finite, validate_period


@dataclass(frozen=True, slots=True)
class MACDValue:
    macd: Value = None
    signal: Value = None
    histogram: Value = None


class MACD:
    """EMA(fast)-EMA(slow), signal EMA of available MACD values."""
    def __init__(self, fast: int = 12, slow: int = 26, signal: int = 9):
        self.fast = validate_period(fast)
        self.slow = validate_period(slow)
        self.signal = validate_period(signal)
        if self.fast >= self.slow:
            raise ValueError("MACD fast period must be smaller than slow period")
        self._fast = EMA(fast)
        self._slow = EMA(slow)
        self._signal = EMA(signal)

    def update(self, close: float) -> MACDValue:
        close = finite(close)
        fast, slow = self._fast.update(close), self._slow.update(close)
        if fast is None or slow is None:
            return MACDValue()
        line = finite(fast-slow)
        signal = self._signal.update(line)
        return MACDValue(line, signal, None if signal is None else finite(line-signal))


def macd(values: Iterable[float], fast: int = 12, slow: int = 26,
         signal: int = 9) -> list[MACDValue]:
    state = MACD(fast, slow, signal)
    return [state.update(value) for value in values]


@dataclass(frozen=True, slots=True)
class DMIValue:
    plus_di: Value = None
    minus_di: Value = None
    dx: Value = None
    adx: Value = None


class DMI:
    """Wilder +DI/-DI and ADX; ties in directional movement give zero."""
    def __init__(self, period: int = 14, adx_period: int | None = None):
        self.period = validate_period(period)
        self.adx_period = validate_period(period if adx_period is None else adx_period)
        self._prev: tuple[float, float, float] | None = None
        self._tr = RMA(self.period)
        self._plus = RMA(self.period)
        self._minus = RMA(self.period)
        self._adx = RMA(self.adx_period)

    def update(self, high: float, low: float, close: float) -> DMIValue:
        high, low, close = validate_price_bar(high, low, close)
        previous = self._prev
        if previous is None:
            self._prev = high, low, close
            return DMIValue()
        prev_high, prev_low, prev_close = previous
        up, down = finite(high-prev_high), finite(prev_low-low)
        tr = true_range(high, low, prev_close)
        self._prev = high, low, close
        smooth_tr = self._tr.update(tr)
        plus = self._plus.update(up if up > down and up > 0 else 0.0)
        minus = self._minus.update(down if down > up and down > 0 else 0.0)
        if smooth_tr is None or plus is None or minus is None:
            return DMIValue()
        plus_di = 100.0*(plus/smooth_tr) if smooth_tr else 0.0
        minus_di = 100.0*(minus/smooth_tr) if smooth_tr else 0.0
        total = plus_di+minus_di
        dx = 100.0*(abs(plus_di-minus_di)/total) if total else 0.0
        return DMIValue(finite(plus_di), finite(minus_di), finite(dx), self._adx.update(dx))


# ADX and DMI share the very same calculation, including both DI lines.
ADX = DMI


def dmi(bars: Iterable[PriceBar], period: int = 14,
        adx_period: int | None = None) -> list[DMIValue]:
    state = DMI(period, adx_period)
    return [state.update(bar.high, bar.low, bar.close) for bar in bars]


def adx(bars: Iterable[PriceBar], period: int = 14,
        adx_period: int | None = None) -> list[DMIValue]:
    return dmi(bars, period, adx_period)
