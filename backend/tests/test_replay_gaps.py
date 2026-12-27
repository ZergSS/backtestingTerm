from datetime import UTC, datetime, timedelta

from app.models.market import Candle, Exchange, Timeframe
from app.replay.clock import ClockState, VirtualClock
from app.replay.engine import ReplayEngine

START = datetime(2024, 1, 1, tzinfo=UTC)
MINUTE = timedelta(minutes=1)


def bar(index):
    opened = START + index * MINUTE
    return Candle(open_time=opened, close_time=opened + MINUTE,
                  open=10, high=12, low=9, close=11, volume=1)


def test_gap_skip_does_not_expose_next_candle_early():
    now = [0.0]
    clock = VirtualClock(START, START + 120 * MINUTE, 60, lambda: now[0])
    engine = ReplayEngine(clock, Exchange.MOEX, Timeframe.M1, [bar(0), bar(60)])
    engine.set_skip_gaps(True)
    engine.play()
    now[0] = 1
    state = engine.snapshot()
    assert state.clock.current == START + 60 * MINUTE
    assert state.clock.state == ClockState.PLAYING
    assert state.processed_minutes == 1
    assert state.skipped_seconds == 59 * 60
    now[0] += 1
    assert engine.snapshot().processed_minutes == 2


def test_gap_skip_disabled_by_default():
    now = [0.0]
    clock = VirtualClock(START, START + 120 * MINUTE, 60, lambda: now[0])
    engine = ReplayEngine(clock, Exchange.MOEX, Timeframe.M1, [bar(60)])
    engine.play()
    now[0] = 1
    assert engine.snapshot().clock.current == START + MINUTE


def test_gap_cannot_jump_beyond_buffer():
    now = [0.0]
    clock = VirtualClock(START, START + 120 * MINUTE, 60, lambda: now[0])
    engine = ReplayEngine(clock, Exchange.MOEX, Timeframe.M1, [])
    engine.initialize_buffer(START + 30 * MINUTE)
    engine.set_skip_gaps(True)
    state = engine.play()
    assert state.clock.current == START + 30 * MINUTE
    assert state.clock.state == ClockState.PLAYING
    assert not state.bars
    engine.append_history([bar(40)], START + 60 * MINUTE)
    state = engine.snapshot()
    assert state.clock.current == START + 40 * MINUTE
    assert not state.bars
