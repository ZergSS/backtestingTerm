"""Compact, lossless base-candle history for long-lived Replay sessions.

The engine validates intervals and ordering before appending. OHLCV already
uses binary64 in Candle, so packing it into double arrays preserves values.
"""
from array import array
from bisect import bisect_right
from datetime import UTC, datetime, timedelta

from app.models.market import Candle


class ReplayHistory:
    def __init__(self, base_seconds: int):
        self.base_seconds = base_seconds
        self._closes = array("q")
        self._ohlcv = array("d")

    def __len__(self):
        return len(self._closes)

    @property
    def packed_bytes(self):
        return len(self._closes)*self._closes.itemsize + len(self._ohlcv)*self._ohlcv.itemsize

    def append_validated(self, rows):
        for row in rows:
            self._closes.append(int(row.close_time.timestamp()))
            self._ohlcv.extend((row.open, row.high, row.low, row.close, row.volume))

    def index_at(self, current: datetime):
        return bisect_right(self._closes, current.timestamp())

    def __getitem__(self, index: int):
        if index < 0:
            index += len(self)
        if not 0 <= index < len(self):
            raise IndexError(index)
        close = datetime.fromtimestamp(self._closes[index], UTC)
        o, h, l, c, volume = self._ohlcv[index*5:index*5+5]
        return Candle.model_construct(
            open_time=close-timedelta(seconds=self.base_seconds), close_time=close,
            open=o, high=h, low=l, close=c, volume=volume,
        )
