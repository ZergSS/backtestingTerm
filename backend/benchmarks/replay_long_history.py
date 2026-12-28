"""Offline load/seek benchmark for 24 calendar months of packed Replay candles."""
import argparse
from datetime import UTC, datetime, timedelta
from time import perf_counter

from app.models.market import Candle, Exchange, Timeframe
from app.replay.clock import VirtualClock
from app.replay.engine import ReplayEngine
from app.replay.sessions import replay_deadline

START = datetime(2023,1,1,tzinfo=UTC)  # includes the leap year 2024


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-seconds",type=int,choices=(30,60),default=60)
    parser.add_argument("--days",type=int,default=(replay_deadline(START)-START).days)
    args=parser.parse_args()
    max_days=(replay_deadline(START)-START).days
    if not 1<=args.days<=max_days:
        parser.error(f"Choose 1–{max_days} days")
    limit=START+timedelta(days=args.days)
    frame=Timeframe.M1 if args.base_seconds==60 else Timeframe.S30
    engine=ReplayEngine(VirtualClock(START,limit),Exchange.BYBIT,frame,[],
                        base_seconds=args.base_seconds,snapshot_limit=5000)
    engine.initialize_buffer(START)
    step=timedelta(seconds=args.base_seconds)
    count=0
    started=perf_counter()
    for day in range(args.days):
        begin=START+timedelta(days=day)
        finish=begin+timedelta(days=1)
        rows=[Candle(open_time=begin+i*step,close_time=begin+(i+1)*step,
                     open=100,high=101,low=99,close=100,volume=1)
              for i in range(86400//args.base_seconds)]
        engine.append_history(rows,finish)
        state=engine.seek(finish)
        count+=len(rows)
    assert state.processed_minutes==count
    assert len(engine._minutes)==count
    assert len(state.bars)==min(count,5000)
    assert state.clock.current==limit
    assert engine._minutes.packed_bytes==count*48
    print(f"Replay: {args.days} days, {count} base candles ({frame.value}), {perf_counter()-started:.3f}s")
    print(f"Packed OHLCV history: {engine._minutes.packed_bytes/1024**2:.2f} MiB; chart bars: {len(state.bars)}")
    print("PASS: verified all daily appends and replay coverage (synthetic data, no network/trading)")


if __name__=="__main__":
    main()
