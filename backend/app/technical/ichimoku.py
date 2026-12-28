"""Causal Ichimoku values and separate chart coordinates."""
from collections import deque
from collections.abc import Iterable
from dataclasses import dataclass

from app.technical.momentum import PriceBar, validate_price_bar
from app.technical.series import Value, finite, validate_period


def _mid(high: float, low: float) -> float:
    total = high+low
    return total/2 if abs(total) != float("inf") else finite(high/2+low/2)


class _Midpoint:
    """Monotonic high/low queues: amortized O(1), bounded by the period."""
    def __init__(self, period: int):
        self.period = period
        self.highs: deque[tuple[int, float]] = deque()
        self.lows: deque[tuple[int, float]] = deque()

    def update(self, i: int, high: float, low: float) -> Value:
        while self.highs and self.highs[0][0] <= i-self.period:
            self.highs.popleft()
        while self.lows and self.lows[0][0] <= i-self.period:
            self.lows.popleft()
        while self.highs and self.highs[-1][1] <= high:
            self.highs.pop()
        while self.lows and self.lows[-1][1] >= low:
            self.lows.pop()
        self.highs.append((i, high))
        self.lows.append((i, low))
        return _mid(self.highs[0][1], self.lows[0][1]) if i+1 >= self.period else None


@dataclass(frozen=True, slots=True)
class IchimokuValue:
    source_index: int
    tenkan: Value
    kijun: Value
    span_a: Value
    span_b: Value
    chikou: float
    cloud_a: Value
    cloud_b: Value
    cloud_source: int | None


class Ichimoku:
    """Raw spans known now; cloud_a/b are the older spans plotted at this bar.

    chikou is the current close, NOT a future close at the earlier plot index.
    Strategy consumers use these source-aligned values, never chart projections.
    """
    def __init__(self, tenkan: int = 9, kijun: int = 26, span_b: int = 52,
                 displacement: int = 26):
        self.tenkan = validate_period(tenkan)
        self.kijun = validate_period(kijun)
        self.span_b = validate_period(span_b)
        self.displacement = validate_period(displacement)
        self._tenkan = _Midpoint(self.tenkan)
        self._kijun = _Midpoint(self.kijun)
        self._span_b = _Midpoint(self.span_b)
        self._cloud: deque[tuple[Value, Value]] = deque(maxlen=self.displacement+1)
        self._index = -1

    def update(self, high: float, low: float, close: float) -> IchimokuValue:
        high, low, close = validate_price_bar(high, low, close)
        self._index += 1
        i = self._index
        t = self._tenkan.update(i, high, low)
        k = self._kijun.update(i, high, low)
        a = _mid(t, k) if t is not None and k is not None else None
        b = self._span_b.update(i, high, low)
        self._cloud.append((a, b))
        source = i-self.displacement if i >= self.displacement else None
        ca, cb = self._cloud[0] if source is not None else (None, None)
        return IchimokuValue(i, t, k, a, b, close, ca, cb, source)


def ichimoku(bars: Iterable[PriceBar], tenkan: int = 9, kijun: int = 26,
             span_b: int = 52, displacement: int = 26) -> list[IchimokuValue]:
    state = Ichimoku(tenkan, kijun, span_b, displacement)
    return [state.update(bar.high, bar.low, bar.close) for bar in bars]


def ichimoku_plot(bars: Iterable[PriceBar], tenkan: int = 9, kijun: int = 26,
                  span_b: int = 52, displacement: int = 26) -> dict[str, list[dict]]:
    """Legacy chart shape. 'source' is availability index; 'index' is display only."""
    state = Ichimoku(tenkan, kijun, span_b, displacement)
    result: dict[str, list[dict]] = {k: [] for k in ("tenkan", "kijun", "span_a", "span_b", "chikou")}
    for bar in bars:
        p = state.update(bar.high, bar.low, bar.close)
        for key, offset in (("tenkan", 0), ("kijun", 0), ("span_a", displacement),
                            ("span_b", displacement), ("chikou", -displacement)):
            value = getattr(p, key)
            index = p.source_index+offset
            if value is not None and index >= 0:
                result[key].append({"index": index, "value": value, "source": p.source_index})
    return result
