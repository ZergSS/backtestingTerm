"""Causal RSI and ATR; previous-close convention shared with the screener."""
from collections.abc import Iterable
from typing import Protocol

from app.technical.series import RMA, Value, apply_series, finite, validate_period


class PriceBar(Protocol):
    high: float
    low: float
    close: float


def validate_price_bar(high: float, low: float, close: float) -> tuple[float, float, float]:
    high, low, close = finite(high), finite(low), finite(close)
    if not low <= close <= high:
        raise ValueError("Invalid OHLC data")
    return high, low, close


def true_range(high: float, low: float, previous_close: float) -> float:
    return finite(max(high-low, abs(high-previous_close), abs(low-previous_close)))


class RSI:
    """Wilder RSI. N changes require N+1 close observations."""
    def __init__(self, period: int = 14):
        self.period = validate_period(period)
        self._prev: Value = None
        self._gain = RMA(period)
        self._loss = RMA(period)

    def update(self, close: float) -> Value:
        close = finite(close)
        previous = self._prev
        if previous is None:
            self._prev = close
            return None
        change = finite(close-previous)
        self._prev = close
        gain = self._gain.update(max(0.0, change))
        loss = self._loss.update(max(0.0, -change))
        if gain is None or loss is None:
            return None
        if gain == loss == 0:
            return 50.0
        if loss == 0:
            return 100.0
        # Equivalent to 100 - 100/(1 + gain/loss), including very small losses.
        return finite(100.0-100.0/(1.0+gain/loss))


class ATR:
    """Wilder ATR. First TR is undefined without a previous observed close."""
    def __init__(self, period: int = 14):
        self.period = validate_period(period)
        self._prev: Value = None
        self._average = RMA(period)

    def update(self, high: float, low: float, close: float) -> Value:
        high, low, close = validate_price_bar(high, low, close)
        previous = self._prev
        if previous is None:
            self._prev = close
            return None
        tr = true_range(high, low, previous)
        self._prev = close
        return self._average.update(tr)


def rsi(values: Iterable[float], period: int = 14) -> list[Value]:
    return apply_series(RSI(period), values)


def atr(bars: Iterable[PriceBar], period: int = 14) -> list[Value]:
    indicator = ATR(period)
    return [indicator.update(bar.high, bar.low, bar.close) for bar in bars]
