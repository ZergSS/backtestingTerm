"""Offline strategy/Replay parity smoke; synthetic data, no network or orders."""
from argparse import ArgumentParser
from dataclasses import asdict
from datetime import UTC, datetime, timedelta
from time import perf_counter
from types import SimpleNamespace

from app.backtest.data import BacktestInput, HistoricalDataset, InstrumentKey
from app.backtest.runner import run_backtest
from app.models.market import Candle, Timeframe
from app.replay.clock import VirtualClock
from app.replay.engine import ReplayEngine
from app.trading import AccountConfig
from benchmarks.backtest_runner import Periodic


def check(exchange, days):
    start=datetime(2024,1,1,tzinfo=UTC)
    minute=timedelta(minutes=1)
    n=days*1440
    instrument=InstrumentKey(exchange=exchange,market="shares" if exchange=="moex" else "linear",
                             symbol="SBER" if exchange=="moex" else "BTCUSDT")
    # Include a warmup prefix and a deterministic gap every 12 hours.
    rows=tuple(Candle(open_time=start+i*minute,close_time=start+(i+1)*minute,
                      open=100+(i%17)/10,high=102,low=99,
                      close=100+(i%17)/10,volume=1)
               for i in range(-60,n) if i<0 or i%720!=719)
    data=HistoricalDataset.from_history(instrument=instrument,warmup_start=start-60*minute,
                                        start=start,end=start+n*minute,candles=rows)
    frozen=BacktestInput.from_config(data,AccountConfig())
    t=perf_counter()
    expected=run_backtest(frozen,Periodic)
    offline_seconds=perf_counter()-t
    assert expected.trades, "fixture should produce virtual trades"
    replay=ReplayEngine(VirtualClock(data.start,data.end),instrument.exchange,Timeframe.M1,rows,
                        snapshot_limit=500)
    replay.stream_spec=SimpleNamespace(market=instrument.market,symbol=instrument.symbol)
    t=perf_counter()
    replay.initialize_strategy(instrument,frozen.account_config(),Periodic,warmup_start=data.warmup_start)
    # Vary chart resolution and polling independently of strategy execution.
    for i in range(1,days*4+1):
        replay.seek(start+i*timedelta(hours=6))
        replay.set_timeframe(Timeframe.M5 if i%2 else Timeframe.M1)
        replay.snapshot()
    execution=replay.strategy_execution
    assert replay.clock.snapshot().current==data.end
    assert execution.processed_bars==expected.processed_bars
    assert execution.warmup_bars==expected.warmup_bars
    assert execution.observed_through==expected.observed_through
    assert tuple(execution.equity_history)==expected.equity_history
    assert tuple(execution.command_log)==expected.command_log
    assert tuple(dict(row) for row in replay.trading.trades)==expected.trades
    assert tuple({**asdict(o),"request":o.request.model_dump()} for o in replay.trading.orders)==expected.orders
    assert replay.trading.snapshot()==expected.final_state
    print(f"PASS: {exchange}/{instrument.symbol}; {expected.processed_bars} closed candles, "
          f"{len(expected.trades)} virtual trades, {len(expected.equity_history)} equity points; "
          f"offline={offline_seconds:.3f}s Replay={perf_counter()-t:.3f}s; exact journals and account")
    print(f"Equity: {expected.final_state['equity']}; input: {expected.input_id}")


def main():
    parser=ArgumentParser(description=__doc__)
    parser.add_argument("--exchange",choices=("both","bybit","moex"),default="both")
    parser.add_argument("--days",type=int,choices=range(1,31),default=2,metavar="1..30")
    args=parser.parse_args()
    for exchange in ("moex","bybit") if args.exchange=="both" else (args.exchange,):
        check(exchange,args.days)


if __name__=="__main__":
    main()
