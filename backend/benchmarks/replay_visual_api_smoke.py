"""Local Docker acceptance: compare saved visual or Python SDK strategy in Replay and Backtest."""
import argparse
import json
from datetime import UTC, date, datetime, time, timedelta
from math import isclose
from pathlib import Path
from time import monotonic, sleep
from uuid import uuid4

import httpx

from app.strategies.acceptance import wait_for_services

EXAMPLES = Path(__file__).resolve().parents[1] / "strategy_examples"


def check(client, exchange, day, timeout, kind="visual", offline=False):
    def call(method, path, **kwargs):
        response = client.request(method, path, **kwargs)
        if response.is_error:
            raise RuntimeError(f"{method} {path}: {response.status_code} {response.text[:1000]}")
        return response.json()

    start = datetime.combine(day, time.min, tzinfo=UTC)
    end = start + timedelta(days=1)
    instrument = dict(exchange=exchange, market="shares" if exchange == "moex" else "linear",
                      symbol="SBER" if exchange == "moex" else "BTCUSDT")
    archive = {}
    warmup_days = 1
    if offline:
        dataset = call("POST", "/api/market/archive/datasets", json={
            "instrument": {**instrument, "base_timeframe": "1m"},
            "start_day": day.isoformat(), "end_day": end.date().isoformat()})
        archive = {"archive_dataset_id": dataset["id"]}
        warmup_days = 0  # one completed archived day, no online warmup
    config = json.loads((EXAMPLES / f"{exchange}_scenario.json").read_text())
    definition = json.loads((EXAMPLES / f"ema_cross_{exchange}.json").read_text())
    definition["name"] = f"Replay API smoke {exchange} {day} {uuid4().hex[:6]}"
    if kind == "python":
        source = """
from decimal import Decimal
from app.strategies.sdk import SignalStrategy, OrderRequest, Submit, Close
class RoundTrip(SignalStrategy):
    submitted = False
    def on_signal(self, context):
        if context.account.positions:
            return [Close(position_id=p.id) for p in context.account.positions if not p.close_pending]
        if not self.submitted and not context.account.pending_orders:
            self.submitted = True
            return [Submit(request=OrderRequest(side="long", margin=Decimal("5000")))]
"""
        draft = {"kind": "python", "name": definition["name"] + " SDK",
                 "source": source,
                 "signal_timeframe": definition["signal_timeframe"]}
    else:
        draft = {"kind": "visual", "definition": definition}
    saved = call("POST", "/api/strategies", json=draft)
    base = {"strategy_id": saved["id"], "revision": 1, "config": config}
    replay = call("POST", "/api/replay", json={**instrument, "timeframe": "1m",
                  "start": start.isoformat(), "end": end.isoformat(), **archive})
    path = "/api/replay/" + replay["id"]
    try:
        body = {**base, "warmup_days": warmup_days}
        state = call("POST", path + "/strategy", json=body)["state"]
        assert state["strategy_attachment"]["strategy_id"] == saved["id"]
        assert state["strategy_attachment"]["revision"] == 1
        assert state["strategy_attachment"]["kind"] == kind
        if kind == "python":
            assert state["strategy_attachment"]["image_id"].startswith("sha256:")
        # Ordinary Backtest must run while the persistent Replay worker is alive.
        job = call("POST", "/api/backtests", json={**base, "instrument": instrument,
                   "warmup_start": (start-timedelta(days=warmup_days)).isoformat(),
                   "start": start.isoformat(), "end": end.isoformat(), **archive})
        print(f"Strategy: {saved['id']}; Backtest: {job['id']}", flush=True)
        job_path = "/api/backtests/" + job["id"]
        deadline = monotonic() + timeout
        while job["status"] not in ("completed", "failed", "cancelled"):
            if monotonic() >= deadline:
                raise TimeoutError(f"Backtest still running: {job_path}")
            sleep(.5)
            job = call("GET", job_path)
        if job["status"] != "completed":
            raise RuntimeError(job["error"] or job["status"])
        expected = call("GET", job_path + "/report")
        assert state["strategy_attachment"]["warmup_bars"] == expected["metadata"]["warmup_bars"]
        assert state["strategy_processed_bars"] == 0
        # The first day is already buffered; seek processes every closed bar.
        state = call("POST", path + "/command", json={"action": "seek",
                     "position": (start+timedelta(hours=12)).isoformat()})
        before = state["strategy_processed_bars"]
        state = call("POST", path + "/strategy", json=body)["state"]
        assert state["strategy_processed_bars"] == before
        state = call("POST", path + "/command", json={"action": "timeframe", "timeframe": "15m"})
        assert state["strategy_processed_bars"] == before
        assert state["strategy_attachment"]["signal_timeframe"] == definition["signal_timeframe"]
        state = call("POST", path + "/command", json={"action": "seek", "position": end.isoformat()})
        assert not state["strategy_error"], state["strategy_error"]
        account = call("GET", path + "/trading")
        diag = call("GET", path + "/strategy/diagnostics", params={"as_of":end.isoformat(),"limit":1000})
        events = diag["events"]["rows"]
        assert not diag["diagnostics_error"], diag["diagnostics_error"]
        assert not diag["events"]["truncated"], "Smoke event count exceeds diagnostic page"
        assert len([e for e in events if e["kind"]=="exit"]) == len(expected["trades"])
        assert len([e for e in events if e["kind"]=="command"]) == len(expected["commands"])
        assert all(datetime.fromisoformat(e["time"]) <= end for e in events)
        if kind == "visual":
            assert diag["indicators"] and diag["samples"]["rows"]
        else:
            assert not diag["samples"]["rows"]
        stats = call("GET", path + "/trading/statistics")
        assert state["strategy_processed_bars"] == job["processed_bars"] > 0
        assert stats["sample_count"] == job["processed_bars"] + 1
        assert account["trade_count"] == len(expected["trades"]) > 0
        # HTTP Replay encodes Decimal as JSON numbers, while Backtest reports
        # use decimal strings. The exact Decimal comparison is in unit tests.
        for replay_value, backtest_value in (
            (account["equity"], expected["account"]["final_equity"]),
            (account["cash"], expected["account"]["final_cash"]),
            (account["realized_pnl"], expected["account"]["closed_net_pnl"]),
        ):
            assert isclose(float(replay_value), float(backtest_value), rel_tol=1e-12, abs_tol=1e-9)
        denied = client.post(path + "/trading/orders", json={"side": "long", "margin": "10"})
        assert denied.status_code == 409, denied.text
        call("DELETE", path + "/trading/account")
        assert not call("GET", path)["state"]["strategy_active"]
        print(f"PASS: {'Offline' if offline else 'Online/hybrid'} {kind}, {exchange}/{instrument['symbol']}; {job['processed_bars']} candles; "
              f"{account['trade_count']} virtual trades; equity={account['equity']}; "
              "saved revision, idempotent attach, timeframe switch, Backtest parity, diagnostics, reset; no real orders")
    finally:
        call("DELETE", path)
    print("Strategy and Backtest retained for inspection; temporary Replay removed.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-url", default="http://127.0.0.1:8005")
    parser.add_argument("--exchange", choices=("both", "moex", "bybit"), default="both")
    parser.add_argument("--date", type=date.fromisoformat, default=date(2025, 12, 1))
    parser.add_argument("--kind", choices=("visual", "python", "both"), default="visual")
    parser.add_argument("--offline", action="store_true", help="Use one frozen archived day; never request online warmup")
    parser.add_argument("--timeout", type=float, default=300)
    args = parser.parse_args()
    if args.date >= datetime.now(UTC).date() or args.timeout <= 0:
        parser.error("Choose a completed UTC day and positive timeout")
    with httpx.Client(base_url=args.base_url, timeout=120, trust_env=False) as client:
        python = args.kind in ("python","both")
        wait_for_services(client,min(args.timeout,60),require_python=python,
                          require_projects=False,require_replay=python)
        print("PASS: Replay services ready",flush=True)
        for kind in ("visual","python") if args.kind == "both" else (args.kind,):
            for exchange in ("moex","bybit") if args.exchange == "both" else (args.exchange,):
                check(client,exchange,args.date,args.timeout,kind,args.offline)
        print("PASS: requested Replay acceptance matrix; no real orders",flush=True)


if __name__ == "__main__":
    main()
