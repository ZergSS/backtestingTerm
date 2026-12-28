"""Synthetic headless run: uv run python -m benchmarks.backtest_runner."""
import argparse
from datetime import UTC, datetime, timedelta
from decimal import Decimal as D
from time import perf_counter

from app.backtest.data import BacktestInput, HistoricalDataset, InstrumentKey, StrategySpec
from app.backtest.reporting import build_report, write_report_directory
from app.backtest.runner import Close, Strategy, Submit, run_backtest
from app.models.market import Candle
from app.trading import AccountConfig, OrderRequest


class Periodic(Strategy):
    """Test workload, not a trading recommendation."""
    def on_bar(self, c):
        if c.index % 120 == 0:
            return [Submit(request=OrderRequest(side="long", margin=D(10)))]
        if c.index % 120 == 60 and c.positions:
            return [Close(position_id=c.positions[0].id)]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--days", type=int, default=90)
    parser.add_argument("--report-dir", help="Export JSON and CSV reports to new files")
    args = parser.parse_args()
    if not 1 <= args.days <= 90:
        parser.error("days must be in [1,90] for this workload")
    start = datetime(2024, 1, 1, tzinfo=UTC)
    minute = timedelta(minutes=1)
    n = args.days*24*60
    t = perf_counter()
    rows = (Candle(open_time=start+i*minute, close_time=start+(i+1)*minute,
                   open=100+(i%17)/10, high=102, low=99,
                   close=100+(i%17)/10, volume=1) for i in range(n))
    data = HistoricalDataset.from_history(
        instrument=InstrumentKey(exchange="bybit", market="linear", symbol="BTCUSDT"),
        warmup_start=start, start=start, end=start+n*minute, candles=rows)
    inputs = BacktestInput.from_config(data, AccountConfig())
    print(f"Dataset: {n} candles, {perf_counter()-t:.3f}s")
    del data
    t = perf_counter()
    result = run_backtest(inputs, Periodic, strategy_spec=StrategySpec.from_parameters(
        "synthetic-periodic", "1", {"entry_every_bars": 120, "close_after_bars": 60, "margin": 10}))
    print(f"Run: {result.processed_bars} candles, {len(result.trades)} trades, "
          f"{len(result.equity_history)} equity points, {perf_counter()-t:.3f}s")
    print(f"Equity: {result.final_state['equity']}; input: {result.input_id}")
    assert result.processed_bars == n and len(result.equity_history) == n+1
    assert len(result.trades) == n//120
    assert not result.final_state["positions"] and not result.final_state["pending_orders"]
    assert all(c.accepted for c in result.command_log)
    if args.report_dir:
        t = perf_counter()
        report = build_report(result)
        write_report_directory(report, args.report_dir)
        print(f"Report: {args.report_dir}; run: {result.run_id}; {perf_counter()-t:.3f}s")


if __name__ == "__main__":
    main()
