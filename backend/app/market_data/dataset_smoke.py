"""API/Docker acceptance of immutable archive selections and virtual offline runs."""
import argparse
from datetime import UTC, date, datetime, time, timedelta
from math import isclose
from time import monotonic, sleep
from uuid import uuid4

import httpx

from app.market_data.download_smoke import call, wait_ready

ROOT = "/api/market/archive/datasets"


def wait(client, path, timeout):
    deadline = monotonic()+timeout
    while monotonic() < deadline:
        job = call(client, "GET", path)
        if job["status"] == "completed":
            return job
        if job["status"] in ("failed", "cancelled"):
            raise RuntimeError(f"{path}: {job.get('error') or job['status']}")
        sleep(.3)
    raise TimeoutError(path)


def check(client, exchange, day, timeout):
    start = datetime.combine(day, time.min, tzinfo=UTC)
    end = start+timedelta(days=1)
    instrument = {"exchange": exchange, "market": "shares" if exchange == "moex" else "linear",
                  "symbol": "SBER" if exchange == "moex" else "BTCUSDT", "base_timeframe": "1m"}
    period = {"instrument": instrument, "start_day": day.isoformat(), "end_day": end.date().isoformat()}
    selected = call(client, "POST", ROOT, json=period)
    dataset_id = selected["id"]
    assert call(client, "POST", ROOT, json=period)["id"] == dataset_id
    count = sum(r["row_count"] for r in selected["days"])
    assert count > 0, "Choose an archived trading day"
    params = {"market": instrument["market"], "symbol": instrument["symbol"], "timeframe": "1m",
              "start": start.isoformat(), "end": end.isoformat(), "archive_dataset_id": dataset_id}
    chart = call(client, "GET", f"/api/market/{exchange}/candles", params=params)
    assert len(chart) == count
    moex = exchange == "moex"
    def rule(operator):
        return {"conditions": [{"left": {"kind": "indicator", "indicator_id": "fast"},
                                "operator": operator,
                                "right": {"kind": "indicator", "indicator_id": "slow"}}]}
    definition = {"name": f"Offline {exchange} {uuid4().hex[:8]}", "signal_timeframe": "5m",
                  "indicators": [{"id": "fast", "kind": "ema", "period": 9},
                                 {"id": "slow", "kind": "ema", "period": 21}],
                  "long_entry": rule("cross_above"), "long_exit": rule("cross_below"),
                  "risk": {"margin": "10000" if moex else "1000", "leverage": 1}}
    config = {"balance": "100000" if moex else "10000", "fee_rate": "0.0005" if moex else "0.00055",
              "max_leverage": "1", "quantity_step": "10" if moex else "0.001",
              "min_quantity": "10" if moex else "0.001", "price_step": "0.01" if moex else "0.1",
              "min_notional": "0"}
    strategy = call(client, "POST", "/api/strategies", json={"kind": "visual", "definition": definition})
    run = {"strategy_id": strategy["id"], "revision": 1, "instrument": instrument,
           "start": start.isoformat(), "end": end.isoformat(), "warmup_start": start.isoformat(),
           "config": config, "archive_dataset_id": dataset_id}
    reports = []
    backtest_ids = []
    for _ in range(2):
        job = call(client, "POST", "/api/backtests", json=run)
        path = "/api/backtests/"+job["id"]
        backtest_ids.append(job["id"])
        wait(client, path, timeout)
        reports.append(call(client, "GET", path+"/report"))
    assert reports[0] == reports[1], "Repeated frozen report changed"
    spec = {"axes": [{"indicator_id": "fast", "field": "period", "values": [5, 9]}]}
    job = call(client, "POST", "/api/optimizations", json={"run": run, "spec": spec})
    path = "/api/optimizations/"+job["id"]
    wait(client, path, timeout)
    optimization_id = job["id"]
    optimization = call(client, "GET", path+"/report")
    assert optimization["input_id"] == reports[0]["metadata"]["input_id"]
    assert len(optimization["trials"]) == 2

    replay = call(client, "POST", "/api/replay", json={
        **{k: instrument[k] for k in ("exchange", "market", "symbol")},
        "start": start.isoformat(), "end": end.isoformat(), "timeframe": "1m",
        "archive_dataset_id": dataset_id})
    path = "/api/replay/"+replay["id"]
    try:
        call(client, "POST", path+"/strategy", json={
            "strategy_id": strategy["id"], "revision": 1, "warmup_days": 0, "config": config})
        call(client, "POST", path+"/command", json={"action": "timeframe", "timeframe": "5m"})
        snapshot = call(client, "POST", path+"/command", json={"action": "seek", "position": end.isoformat()})
        assert snapshot["strategy_processed_bars"] == count
        account = call(client, "GET", path+"/trading")
        assert isclose(float(account["equity"]), float(reports[0]["statistics"]["final_equity"]),
                       rel_tol=1e-12, abs_tol=1e-9)
    finally:
        client.delete(path).raise_for_status()
    print(f"PASS: {exchange}/{instrument['symbol']}; {count} candles; archive set={dataset_id}; "
          f"input={optimization['input_id']}; chart, Replay, repeated Backtest and optimization; no real orders")
    return {"dataset_id": dataset_id, "backtest_ids": backtest_ids, "optimization_id": optimization_id}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-url", default="http://127.0.0.1:8000")
    parser.add_argument("--exchange", choices=("both", "moex", "bybit"), default="both")
    parser.add_argument("--date", type=date.fromisoformat, default=date(2025, 12, 1))
    parser.add_argument("--timeout", type=float, default=180)
    args = parser.parse_args()
    if args.date >= datetime.now(UTC).date() or args.timeout <= 0:
        parser.error("Choose a completed UTC day and positive timeout")
    with httpx.Client(base_url=args.base_url, timeout=60, trust_env=False) as client:
        wait_ready(client, 60)
        for exchange in ("moex", "bybit") if args.exchange == "both" else (args.exchange,):
            check(client, exchange, args.date, args.timeout)
    print("PASS: Offline archive acceptance; pinned datasets and reports retained, temporary Replay removed")


if __name__ == "__main__":
    main()
