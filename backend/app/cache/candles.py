"""Bounded in-process LRU cache for immutable historical candle chunks."""
from collections import OrderedDict
from time import monotonic

from app.models.market import Candle


class CandleCache:
    def __init__(self, max_candles: int = 250_000, ttl: float = 86_400,
                 max_entries: int = 2048):
        if min(max_candles, ttl, max_entries) <= 0:
            raise ValueError("Cache limits must be positive")
        self.max_candles = max_candles
        self.max_entries = max_entries
        self.ttl = ttl
        self.entries = OrderedDict()
        self.candles = self.hits = self.misses = self.evictions = 0

    def _remove(self, key):
        _, rows = self.entries.pop(key)
        self.candles -= len(rows)

    def prune(self):
        now = monotonic()
        for key, (expires, _) in list(self.entries.items()):
            if expires <= now:
                self._remove(key)

    def get(self, key) -> tuple[Candle, ...] | None:
        item = self.entries.get(key)
        if item is not None and item[0] <= monotonic():
            self._remove(key)
            item = None
        if item is None:
            self.misses += 1
            return None
        self.hits += 1
        self.entries.move_to_end(key)
        return item[1]

    def put(self, key, rows: tuple[Candle, ...]):
        self.prune()
        if key in self.entries:
            self._remove(key)
        if len(rows) > self.max_candles:
            return
        self.entries[key] = (monotonic() + self.ttl, rows)
        self.candles += len(rows)
        while self.candles > self.max_candles or len(self.entries) > self.max_entries:
            self._remove(next(iter(self.entries)))
            self.evictions += 1

    def stats(self):
        self.prune()
        return dict(entries=len(self.entries), candles=self.candles,
                    hits=self.hits, misses=self.misses, evictions=self.evictions,
                    max_candles=self.max_candles, max_entries=self.max_entries,
                    ttl_seconds=self.ttl)

    def clear(self):
        self.entries.clear()
        self.candles = 0
