"""Synthetic headless run: uv run python -m benchmarks.backtest_runner."""
import argparse
from datetime import UTC, datetime, timedelta
from decimal import Decimal as D
from time import perf_counter
from threading import Event
import gzip
import json

from app.history_period import history_deadline
from app.strategies.artifacts import pack_input
from app.strategies.service import make_artifacts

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
    parser.add_argument("--packed-report", action="store_true", help="Exercise compressed service artifacts and preview")
    args = parser.parse_args()
    start = datetime(2024, 1, 1, tzinfo=UTC)
    maximum = (history_deadline(start)-start).days
    if not 1 <= args.days <= maximum:
        parser.error(f"days must be in [1,{maximum}] for this workload")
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
    if args.packed_report:
        snapshot=pack_input(inputs,Event())
        print(f"Input snapshot: {len(snapshot)/2**20:.2f} MiB",flush=True)
        del snapshot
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
    del inputs
    if args.packed_report:
        t=perf_counter()
        summary,full,exports=make_artifacts(result,Event())
        preview=json.loads(gzip.decompress(exports["preview"]))
        assert len(preview["statistics"]["curve"])<=5000
        assert preview["metadata"]["sample_count"]==n+1
        assert len(preview["trades"])==len(result.trades)
        print(f"Packed report: {len(full)/2**20:.2f} MiB; exports: {sum(map(len,exports.values()))/2**20:.2f} MiB; "
              f"preview: {len(preview['statistics']['curve'])} points; {perf_counter()-t:.3f}s",flush=True)
    if args.report_dir:
        t = perf_counter()
        report = build_report(result)
        write_report_directory(report, args.report_dir)
        print(f"Report: {args.report_dir}; run: {result.run_id}; {perf_counter()-t:.3f}s")


if __name__ == "__main__":
    main()
