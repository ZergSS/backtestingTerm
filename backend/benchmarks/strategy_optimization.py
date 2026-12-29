"""Offline smoke/benchmark for visual grid and seeded random optimization."""
import argparse
from datetime import UTC, datetime, timedelta
from math import sin
from pathlib import Path
from time import perf_counter

from app.backtest.data import BacktestInput, HistoricalDataset, InstrumentKey
from app.models.market import Candle
from app.strategies.optimization import OptimizationSpec, ParameterAxis, optimize_visual
from app.strategies.visual import VisualStrategyDefinition
from app.trading import AccountConfig


def example(days=2):
    start = datetime(2024, 1, 1, tzinfo=UTC)
    minute = timedelta(minutes=1)
    warmup = 300
    rows = []
    for i in range(-warmup, days*1440):
        price = 100+8*sin(i/30)+2*sin(i/7)
        rows.append(Candle(open_time=start+i*minute, close_time=start+(i+1)*minute,
                           open=price, high=price+1, low=price-1, close=price, volume=100))
    dataset = HistoricalDataset.from_history(
        instrument=InstrumentKey(exchange="bybit", market="linear", symbol="BTCUSDT"),
        warmup_start=start-warmup*minute, start=start, end=start+days*1440*minute, candles=rows)
    template = VisualStrategyDefinition.model_validate_json(
        Path(__file__).resolve().parents[1].joinpath("strategy_examples/ema_cross.json").read_text())
    return BacktestInput.from_config(dataset, AccountConfig()), template


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--days", type=int, default=2, choices=range(1, 91), metavar="1..90")
    parser.add_argument("--method", choices=("grid", "random"), default="grid")
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    inputs, template = example(args.days)
    spec = OptimizationSpec(method=args.method, max_trials=9 if args.method == "grid" else 4,
                            seed=42, axes=(
        ParameterAxis(indicator_id="fast", field="period", values=(5, 9, 12)),
        ParameterAxis(indicator_id="slow", field="period", values=(18, 21, 30))))
    start = perf_counter()
    first = optimize_visual(inputs, template, spec)
    assert first.ranking, "Expected at least one rankable candidate"
    second = optimize_visual(inputs, template, spec)
    assert first == second, "Repeat must be identical"
    print(f"{spec.method}: {len(first.trials)}/{spec.cardinality} candidates; "
          f"{len(inputs.dataset.candles)} candles; repeated in {perf_counter()-start:.3f}s")
    by_index = {trial.index: trial for trial in first.trials}
    for index in first.ranking:
        trial = by_index[index]
        print(f"EMA {trial.values[0]}/{trial.values[1]}: return={trial.return_pct}%, "
              f"drawdown={trial.max_drawdown_pct}%, trades={trial.trade_count}")
    print(f"PASS: identical reports; input={first.input_id}; synthetic data, no real orders")
    if args.output:
        with args.output.open("x", encoding="utf-8") as file:
            file.write(first.model_dump_json(indent=2))


if __name__ == "__main__":
    main()
