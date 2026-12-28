"""Synthetic compute benchmark: run from backend with uv run python -m benchmarks.equity_replay."""
import argparse
from datetime import UTC, datetime, timedelta
from time import perf_counter
from decimal import Decimal as D

from app.trading import TradingEngine, AccountConfig, OrderRequest
from app.models.market import Candle, Exchange, Timeframe
from app.replay.clock import VirtualClock
from app.replay.engine import ReplayEngine

START = datetime(2024, 1, 1, tzinfo=UTC)
MINUTE = timedelta(minutes=1)


def bar(start, i):
    return Candle(open_time=start+i*MINUTE, close_time=start+(i+1)*MINUTE,
                  open=100, high=100, low=100, close=100, volume=1)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--trades", type=int, default=1000, choices=range(1, 10001), metavar="N")
    parser.add_argument("--samples", type=int, default=2000)
    parser.add_argument("--days", type=int, default=90)
    args = parser.parse_args()
    if args.samples < 1 or args.days < 1:
        parser.error("samples and days must be positive")
    config = AccountConfig(fee_rate=D(0))
    a = TradingEngine(config, START, D(100))
    for i in range(args.trades):
        t = START+2*i*MINUTE
        o = a.submit(OrderRequest(side="long", margin=D(10)), t)
        a.on_candle(bar(START, 2*i))
        a.request_close(t+MINUTE, o.id)
        a.on_candle(bar(START, 2*i+1))
    assert len(a.trades) == args.trades

    for name, fn in [("snapshot", lambda: a.snapshot()["equity"]), ("equity", a.equity)]:
        t = perf_counter()
        for _ in range(args.samples):
            assert fn() == D(1000)
        print(f"{name}: {args.samples} samples, {perf_counter()-t:.6f}s")

    start = START+2*args.trades*MINUTE
    n = args.days*24*60
    replay = ReplayEngine(VirtualClock(start, start+n*MINUTE), Exchange.BYBIT,
                          Timeframe.H1, (bar(start, i) for i in range(n)))
    replay.initialize_trading(config)
    # Seed with a real, fully closed synthetic journal. Time only the replay advance.
    replay.trading = a
    t = perf_counter()
    replay.seek(start+n*MINUTE)
    print(f"Replay: {n} candles, {len(replay.equity_history)} points, {perf_counter()-t:.3f}s")
    assert len(replay.equity_history) == n+1
    assert replay.equity_history[-1].equity == D(1000)


if __name__ == "__main__":
    main()
