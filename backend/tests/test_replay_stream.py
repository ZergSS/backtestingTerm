from datetime import UTC, datetime, timedelta

import pytest

from app.models.market import Candle, Exchange, Timeframe
from app.replay.clock import ClockState, VirtualClock
from app.replay.engine import ReplayEngine

START = datetime(2024, 1, 1, tzinfo=UTC)
MINUTE = timedelta(minutes=1)


def minute(index):
    start = START + index * MINUTE
    return Candle(open_time=start, close_time=start + MINUTE,
                  open=10, high=12, low=9, close=11, volume=1)


def test_buffer_stall_and_resume():
    now = [0.0]
    clock = VirtualClock(START, START + 10 * MINUTE, 60, lambda: now[0])
    engine = ReplayEngine(clock, Exchange.BYBIT, Timeframe.M5,
                          [minute(i) for i in range(3)])
    engine.initialize_buffer(START + 3 * MINUTE)
    engine.play()
    now[0] = 100
    state = engine.snapshot()
    assert state.clock.current == START + 3 * MINUTE
    assert state.clock.state == ClockState.PLAYING
    assert state.processed_minutes == 3
    engine.append_history([minute(i) for i in range(3, 6)], START + 6 * MINUTE)
    assert engine.snapshot().clock.current == START + 3 * MINUTE
    now[0] += 2
    state = engine.snapshot()
    assert state.clock.current == START + 5 * MINUTE
    assert state.processed_minutes == 5
    assert state.bars[0].closed
    assert state.bars[0].candle.volume == 5


def test_seek_cannot_cross_buffer():
    clock = VirtualClock(START, START + 10 * MINUTE)
    engine = ReplayEngine(clock, Exchange.BYBIT, Timeframe.M1, [minute(0)])
    engine.initialize_buffer(START + MINUTE)
    with pytest.raises(ValueError):
        engine.seek(START + 2 * MINUTE)
    assert engine.step().clock.current == START + MINUTE
    assert engine.step().clock.current == START + MINUTE


def test_empty_interval_advances_coverage_without_fake_candles():
    clock = VirtualClock(START, START + 10 * MINUTE)
    engine = ReplayEngine(clock, Exchange.MOEX, Timeframe.M1, [])
    engine.initialize_buffer(START + MINUTE)
    engine.append_history([], START + 3 * MINUTE)
    state = engine.seek(START + 3 * MINUTE)
    assert state.bars == ()
    assert state.buffered_until == START + 3 * MINUTE
