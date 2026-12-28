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


def test_replay_deadline_two_calendar_years_utc_and_leap_day():
    from app.replay.sessions import replay_deadline
    from datetime import timezone
    assert replay_deadline(datetime(2020,2,29,12,34,tzinfo=UTC)) == datetime(2022,2,28,12,34,tzinfo=UTC)
    offset = timezone(timedelta(hours=3))
    assert replay_deadline(datetime(2021,12,31,1,30,tzinfo=offset)) == datetime(2023,12,30,22,30,tzinfo=UTC)


def test_compact_history_preserves_prices_instants_and_rejects_bad_append():
    from datetime import timezone
    from app.replay.history import ReplayHistory
    offset = timezone(timedelta(hours=3))
    row = minute(0).model_copy(update={
        "open_time":START.astimezone(offset), "close_time":(START+MINUTE).astimezone(offset),
        "volume":0.12345678901234567,
    })
    history=ReplayHistory(60)
    history.append_validated([row, minute(1)])
    assert history[0] == row
    assert history[-1] == minute(1)
    assert history.index_at(START+MINUTE-timedelta(microseconds=1)) == 0
    assert history.index_at(START+MINUTE) == 1
    assert history.packed_bytes == 2*48
    engine = ReplayEngine(VirtualClock(START,START+10*MINUTE),Exchange.BYBIT,Timeframe.M1, [row])
    engine.initialize_buffer(START+MINUTE)
    with pytest.raises(ValueError):
        engine.append_history([minute(1),minute(1)],START+3*MINUTE)
    assert len(engine._minutes)==1
    assert engine.buffered_until == START+MINUTE


def test_long_replay_bounded_snapshots_and_rebuild_from_preserved_base():
    engine=ReplayEngine(VirtualClock(START, START+timedelta(days=731)),Exchange.BYBIT,Timeframe.M1, [],
                        snapshot_limit=5)
    engine.initialize_buffer(START)
    # Sparse actual candles; empty intervals do not produce artificial bars.
    rows=[]
    for i in range(731):
        t=START+timedelta(days=i)
        row=Candle(open_time=t,close_time=t+MINUTE,open=10,high=12,low=9,close=11,volume=i+1)
        rows.append(row)
        engine.append_history([row],t+timedelta(days=1))
    state=engine.seek(engine.clock.end)
    assert state.processed_minutes==731
    assert [b.candle for b in state.bars]==rows[-5:]
    assert len(engine._aggregator._bars)==5
    daily=engine.set_timeframe(Timeframe.D1)
    assert [b.candle.volume for b in daily.bars]==[r.volume for r in rows[-5:]]
    rewound=engine.seek(START+timedelta(days=2))
    assert rewound.processed_minutes==2
    assert len(rewound.bars)==2
    minute_state=engine.set_timeframe(Timeframe.M1)
    assert [b.candle for b in minute_state.bars]==rows[:2]
    assert len(engine._minutes)==731


def test_snapshot_bound_does_not_skip_trading_or_equity_events():
    from app.trading import AccountConfig
    rows=[minute(i) for i in range(10)]
    engine=ReplayEngine(VirtualClock(START,START+10*MINUTE),Exchange.BYBIT,Timeframe.M1,rows,snapshot_limit=3)
    engine.initialize_trading(AccountConfig())
    state=engine.seek(engine.clock.end)
    assert state.processed_minutes==10
    assert engine.trade_cursor==10
    assert len(engine.equity_history)==11
    assert [b.candle for b in state.bars]==rows[-3:]
    assert engine.equity_history[-1].time==engine.clock.end


def test_reports_gap_separately_from_buffer_boundary():
    clock=VirtualClock(START,START+timedelta(hours=2))
    engine=ReplayEngine(clock,Exchange.MOEX,Timeframe.M5,[minute(0)])
    engine.initialize_buffer(START+timedelta(hours=1))
    state=engine.seek(START+timedelta(minutes=10))
    assert state.waiting_for_candle and not state.buffer_stalled
    assert len(state.bars)==1
    state=engine.seek(START+timedelta(hours=1))
    assert state.buffer_stalled and not state.waiting_for_candle
    next_row=minute(60)
    engine.append_history([next_row],START+timedelta(hours=2))
    state=engine.seek(next_row.close_time)
    assert not state.buffer_stalled and not state.waiting_for_candle
    assert len(state.bars)==2
