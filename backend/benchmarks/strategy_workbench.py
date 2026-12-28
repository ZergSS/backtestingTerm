"""Compare a visual definition with an equivalent Python SDK strategy."""
import argparse
from datetime import UTC, datetime, timedelta
from math import sin
from pathlib import Path
from time import perf_counter

from app.backtest.data import BacktestInput, HistoricalDataset, InstrumentKey, StrategySpec
from app.backtest.reporting import build_report, write_report_directory
from app.models.market import Candle
from app.strategies.sdk import run_strategy
from app.strategies.visual import VisualStrategyDefinition, run_visual
from app.trading import AccountConfig
from strategy_examples.ema_cross import EMACross


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--days",type=int,default=2)
    parser.add_argument("--report-dir",type=Path)
    parser.add_argument("--save-input",type=Path)
    args=parser.parse_args()
    if not 1<=args.days<=90:
        parser.error("days must be in [1,90]")
    start=datetime(2024,1,1,tzinfo=UTC)
    minute=timedelta(minutes=1)
    n=args.days*1440
    warmup=120
    rows=[]
    for i in range(-warmup,n):
        value=100+8*sin(i/30)+2*sin(i/7)
        rows.append(Candle(open_time=start+i*minute,close_time=start+(i+1)*minute,
                           open=value,high=value+1,low=value-1,close=value,volume=100))
    data=HistoricalDataset.from_history(
        instrument=InstrumentKey(exchange="bybit",market="linear",symbol="BTCUSDT"),
        warmup_start=start-warmup*minute,start=start,end=start+n*minute,candles=rows)
    inputs=BacktestInput.from_config(data,AccountConfig())
    if args.save_input:
        with args.save_input.open("x",encoding="utf-8") as file:
            file.write(inputs.model_dump_json())
    definition=VisualStrategyDefinition.model_validate_json(
        Path(__file__).resolve().parents[1].joinpath("strategy_examples/ema_cross.json").read_text())
    t=perf_counter()
    visual=run_visual(inputs,definition)
    python=run_strategy(inputs,EMACross,signal_timeframe="5m",strategy_spec=StrategySpec.from_parameters(
        "python-ema-cross","1",{"fast":9,"slow":21,"margin":10}))
    assert visual.orders==python.orders
    assert visual.trades==python.trades
    assert visual.equity_history==python.equity_history
    assert visual.command_log==python.command_log
    assert visual.final_state==python.final_state
    assert visual.trades
    assert visual.run_id!=python.run_id
    print(f"PASS: {n} base candles, {n//5} trading 5m candles, "
          f"{len(visual.trades)} closed trades, identical visual/Python results; {perf_counter()-t:.3f}s")
    print(f"Equity: {visual.final_state['equity']}; input: {visual.input_id}")
    if args.report_dir:
        for name,result in (("visual",visual),("python",python)):
            folder=args.report_dir/name
            folder.mkdir(parents=True,exist_ok=False)
            write_report_directory(build_report(result),folder)
            print(f"{name}: {folder}; run: {result.run_id}")


if __name__=="__main__":
    main()
