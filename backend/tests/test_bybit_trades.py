import gzip
import io
from datetime import UTC, datetime, timedelta

import pytest

from app.models.market import Exchange, Timeframe
from app.providers.bybit_trades import aggregate_trades
from app.replay.clock import VirtualClock
from app.replay.engine import ReplayEngine

DAY = datetime(2024, 1, 1, tzinfo=UTC)


def archive():
    base = int(DAY.timestamp())
    data = (
        "timestamp,price,size\n"
        f"{base + 29}.5,12,2\n"
        f"{base + 1}.1,10,1\n"
        f"{base + 15}.0,8,3\n"
        f"{base + 30}.0,20,4\n"
    )
    return io.BytesIO(gzip.compress(data.encode()))


def test_archive_ohlcv():
    first, second = aggregate_trades(archive(), DAY)
    assert (first.open, first.high, first.low, first.close, first.volume) == (10, 12, 8, 12, 6)
    assert second.open_time == DAY + timedelta(seconds=30)
    assert second.close_time == DAY + timedelta(minutes=1)
    assert second.volume == 4


def test_replay_30s_causality():
    rows = aggregate_trades(archive(), DAY)
    clock = VirtualClock(DAY, DAY + timedelta(minutes=1))
    engine = ReplayEngine(clock, Exchange.BYBIT, Timeframe.S30, rows, base_seconds=30)
    assert engine.snapshot().bars == ()
    state = engine.step_bar()
    assert state.clock.current == DAY + timedelta(seconds=30)
    assert len(state.bars) == 1
    assert state.bars[0].candle.close == 12
    state = engine.set_timeframe(Timeframe.M1)
    assert not state.bars[0].closed
    assert state.bars[0].candle.volume == 6
    state = engine.step_bar()
    assert state.bars[0].closed
    assert state.bars[0].candle.volume == 10


def test_minute_session_cannot_switch_to_30s():
    clock = VirtualClock(DAY, DAY + timedelta(minutes=1))
    engine = ReplayEngine(clock, Exchange.BYBIT, Timeframe.M1, [])
    with pytest.raises(ValueError):
        engine.set_timeframe(Timeframe.S30)
