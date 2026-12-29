"""Local API acceptance: real historical data, virtual optimization, frozen candidate."""
import argparse
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
import json
from pathlib import Path
from time import monotonic, sleep
from uuid import uuid4

import httpx

EXAMPLES = Path(__file__).resolve().parents[1] / "strategy_examples"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-url", default="http://127.0.0.1:8005")
    parser.add_argument("--exchange", choices=("moex", "bybit"), required=True)
    parser.add_argument("--date", type=date.fromisoformat, required=True)
    parser.add_argument("--timeout", type=float, default=300)
    args = parser.parse_args()
    start = datetime.combine(args.date, time.min, tzinfo=UTC)
    end = start + timedelta(days=1)
    if end > datetime.now(UTC) or args.timeout <= 0:
        parser.error("Choose a completed UTC day and positive timeout")
    moex = args.exchange == "moex"
    definition = json.loads((EXAMPLES / f"ema_cross_{args.exchange}.json").read_text())
    definition["name"] = f"Optimization smoke {args.exchange} {uuid4().hex[:8]}"
    config = json.loads((EXAMPLES / f"{args.exchange}_scenario.json").read_text())

    with httpx.Client(base_url=args.base_url, timeout=30) as client:
        def call(method, path, **kwargs):
            response = client.request(method, path, **kwargs)
            if response.is_error:
                raise RuntimeError(f"{response.status_code} {response.text[:1000]}")
            return response.json()

        def wait(path, counter):
            deadline = monotonic() + args.timeout
            previous = None
            while monotonic() < deadline:
                job = call("GET", path)
                state = (job["status"], job[f"processed_{counter}"], job[f"total_{counter}"])
                if state != previous:
                    print(f"{path}: {state[0]} {state[1]}/{state[2]}", flush=True)
                    previous = state
                if state[0] == "completed":
                    return job
                if state[0] in ("cancelled", "failed"):
                    raise RuntimeError(job["error"] or state[0])
                sleep(.4)
            raise TimeoutError(f"{path}: still in progress; inspect job or cancel via API")

        strategy = call("POST", "/api/strategies", json={"kind":"visual","definition":definition})
        run = dict(strategy_id=strategy["id"], revision=1,
                   instrument=dict(exchange=args.exchange, market="shares" if moex else "linear",
                                   symbol="SBER" if moex else "BTCUSDT"),
                   warmup_start=(start-timedelta(days=1)).isoformat(),
                   start=start.isoformat(), end=end.isoformat(), config=config)
        spec = dict(method="grid", objective="return_pct", axes=[
            dict(indicator_id="fast",field="period",values=[5,9]),
            dict(indicator_id="slow",field="period",values=[18,21])])
        job = call("POST", "/api/optimizations", json={"run":run,"spec":spec})
        path = f"/api/optimizations/{job['id']}"
        print(f"Strategy: {strategy['id']}; optimization: {job['id']}", flush=True)
        finished = wait(path, "trials")
        assert finished["processed_trials"] == finished["total_trials"] == 4
        report = call("GET", path+"/report")
        assert len(report["trials"]) == 4 and report["ranking"], "No rankable candidates"
        best = next(t for t in report["trials"] if t["index"] == report["ranking"][0])
        candidate = call("POST", path+f"/trials/{best['index']}/backtest")
        backtest = f"/api/backtests/{candidate['id']}"
        wait(backtest,"bars")
        full = call("GET",backtest+"/report")
        assert full["metadata"]["input_id"] == report["input_id"]
        assert full["metadata"]["run_id"] == best["run_id"]
        assert Decimal(full["statistics"]["return_pct"]) == Decimal(best["return_pct"])
        assert Decimal(full["statistics"]["max_drawdown_pct"]) == Decimal(best["max_drawdown_pct"])
        assert full["statistics"]["overall"]["trade_count"] == best["trade_count"]
        assert call("GET",path+"/export/input") == call("GET",backtest+"/export/input")
        assert call("GET",path+"/export/report") == report
        print(f"Best: EMA {best['values']}; return={best['return_pct']}%; trades={best['trade_count']}")
        print(f"PASS: persisted optimization and exact candidate backtest; input={report['input_id']}; no real orders")
        print("Strategy and jobs retained for UI inspection.")


if __name__ == "__main__":
    main()
