from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest

from app.models.market import Candle, Exchange, Timeframe
from app.replay.aggregator import TimeframeAggregator, bucket_bounds
from app.replay.clock import VirtualClock
from app.replay.engine import ReplayEngine

START = datetime(2024, 1, 1, 10, tzinfo=UTC)
MINUTE = timedelta(minutes=1)


def minute(index):
    start = START + index * MINUTE
    return Candle(open_time=start, close_time=start + MINUTE,
                  open=100 + index, high=102 + index, low=99 + index,
                  close=101 + index, volume=10)


def engine():
    return ReplayEngine(VirtualClock(START, START + 10 * MINUTE),
                        Exchange.BYBIT, Timeframe.M5,
                        [minute(i) for i in range(10)])


def test_no_future_data_and_partial_bar():
    replay = engine()
    assert replay.snapshot().bars == ()
    state = replay.seek(START + timedelta(minutes=3, seconds=30))
    assert state.processed_minutes == 3
    bar, = state.bars
    assert not bar.closed
    assert bar.available_at == START + 3 * MINUTE
    assert (bar.candle.open, bar.candle.high, bar.candle.low,
            bar.candle.close, bar.candle.volume) == (100, 104, 99, 103, 30)
    state = replay.seek(START + 5 * MINUTE)
    assert state.bars[0].closed
    assert state.bars[0].candle.volume == 50


def test_rewind_and_change_timeframe():
    replay = engine()
    original = replay.seek(START + 3 * MINUTE)
    replay.seek(START + 8 * MINUTE)
    rewound = replay.seek(START + 3 * MINUTE)
    assert rewound.revision == original.revision + 1
    assert replace(rewound, revision=original.revision) == original
    state = replay.set_timeframe(Timeframe.M1)
    assert state.revision == rewound.revision + 1
    assert state.clock.current == original.clock.current
    assert len(state.bars) == 3
    assert all(bar.closed for bar in state.bars)


def test_gap_has_no_synthetic_bars():
    agg = TimeframeAggregator(Exchange.BYBIT, Timeframe.M5)
    agg.ingest(minute(0), START + MINUTE)
    agg.ingest(minute(10), START + 11 * MINUTE)
    bars = agg.snapshot(START + 11 * MINUTE)
    assert len(bars) == 2
    assert bars[0].closed
    assert not bars[1].closed


def test_reject_future_and_duplicate():
    agg = TimeframeAggregator(Exchange.BYBIT, Timeframe.M5)
    with pytest.raises(ValueError):
        agg.ingest(minute(0), START)
    agg.ingest(minute(0), START + MINUTE)
    with pytest.raises(ValueError):
        agg.ingest(minute(0), START + MINUTE)


def test_moex_month_boundary():
    begin, end = bucket_bounds(datetime(2024, 2, 1, tzinfo=UTC),
                               Exchange.MOEX, Timeframe.MONTH)
    assert begin == datetime(2024, 1, 31, 21, tzinfo=UTC)
    assert end == datetime(2024, 2, 29, 21, tzinfo=UTC)


def test_fast_play_consumes_every_minute():
    now = [0.0]
    clock = VirtualClock(START, START + 10 * MINUTE, 3600, lambda: now[0])
    replay = ReplayEngine(clock, Exchange.BYBIT, Timeframe.M5,
                          [minute(i) for i in range(10)])
    replay.play()
    now[0] = 1
    state = replay.snapshot()
    assert state.processed_minutes == 10
    assert len(state.bars) == 2
    assert sum(bar.candle.volume for bar in state.bars) == 100
    assert all(bar.closed for bar in state.bars)
