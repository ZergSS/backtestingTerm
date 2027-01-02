"""v0.13.0: deployed parallel TPE load acceptance with durable restart receipt.

Only creates uniquely named virtual SDK strategies and jobs. Run prepare,
restart backend/PostgreSQL while the test jobs are paused, then run verify.
No Docker privileges or exchange trading credentials are required by this CLI.
"""
import argparse
import csv
from datetime import UTC, date, datetime
from decimal import Decimal
from hashlib import sha256
from io import BytesIO, StringIO
import json
from pathlib import Path
from time import monotonic, sleep
from uuid import uuid4

import httpx
from openpyxl import load_workbook

from app.strategies.acceptance import SDK, call, require, scenario, wait, wait_for_services
from app.strategies.models import OptimizationRequest

ROOT = "/api/optimizations"
SOURCE = SDK.replace("from signals import direction\n", "").replace(" and direction(2, 1) == 1", "")
RECEIPT = Path("/tmp/zergs-v013-research-receipt.json")
FAILURES = {"failed", "cancelled"}


def digest(value):
    return sha256(json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()).hexdigest()


def plan(payload, trials, workers, timeout):
    spec = {
        "kind": "python", "method": "tpe", "optimizer": "platform", "seed": 42,
        "max_trials": trials, "min_trades": 1, "pareto": True, "objective": "return_pct",
        "parallel_workers": workers,
        "tpe": {"version": "4.6.0", "algorithm": "1", "startup_trials": 8},
        "research_budget": {"bar_evaluations": 2880 * trials, "time_limit_seconds": int(timeout)},
        "axes": [
            {"field": "margin", "value_type": "int", "values": list(range(10000, 26000, 1000))},
            {"field": "entry_after", "value_type": "int", "values": list(range(1, 9))},
            {"scope": "scenario", "field": "signal_timeframe", "value_type": "int", "values": [5, 15]},
        ],
    }
    validated = OptimizationRequest.model_validate({"run": payload, "spec": spec})
    require(validated.spec.trial_count == trials, "Requested trial count exceeds search space")
    return validated.model_dump(mode="json")


def start(client, body):
    job = call(client, "POST", ROOT, status=202, json=body).json()
    require(job["resumable"], "Checkpoint support missing")
    path = ROOT + "/" + job["id"]
    print(f"  Job: {job['id']}", flush=True)
    return path


def checkpoint(client, path, count):
    """API pages newest first; reconstruct committed proposal order."""
    rows = []
    for offset in range(0, count, 100):
        page = call(client, "GET", path + "/checkpoint",
                    params={"limit": min(100, count-offset), "offset": offset}).json()
        require(len(page) == min(100, count-offset), "Checkpoint page length differs")
        rows.extend(page)
    require(len({t["index"] for t in rows}) == count, "Duplicate checkpoint indices")
    if count:
        require(not call(client, "GET", path + "/checkpoint", params={"limit": 1, "offset": count}).json(),
                "Unexpected additional checkpoint")
    return list(reversed(rows))


def check_trials(report, count):
    rows = report["trials"]
    require(report["kind"] == "python" and report["spec"]["method"] == "tpe", "Wrong research engine")
    require(len(rows) == count and len({t["index"] for t in rows}) == count, "Trial count/uniqueness differs")
    require(all(t["run_id"] and t["scenario"] and t["sampling"] and t["trade_count"] >= 1
                and t["status"] == "completed" for t in rows), "Missing completed, traded or traced candidate")
    require(len({t["run_id"] for t in rows}) == count, "Candidate run identity collision")
    require(len(report["ranking"]) == count and bool(report["pareto_front"]), "Ranking or Pareto missing")
    return rows


def completed(client, path, trials, timeout):
    job = wait(client, path, timeout, done={"completed"}, failures=FAILURES | {"paused"})
    require(job["processed_trials"] == job["total_trials"] == trials, "Incomplete research progress")
    report = call(client, "GET", path + "/report").json()
    rows = check_trials(report, trials)
    require(checkpoint(client, path, trials) == rows, "Checkpoint order or content differs from final report")
    return job, report


def pause_after_progress(client, path, count, workers, timeout):
    deadline = monotonic() + timeout
    threshold = max(workers, min(8, count//4))
    previous = None
    while monotonic() < deadline:
        job = call(client, "GET", path).json()
        state = job["status"]
        if state in FAILURES | {"completed", "paused", "reporting"}:
            raise RuntimeError(f"Cannot exercise mid-run pause: {path} {state} {job.get('error') or ''}")
        progress = job["processed_trials"]
        if progress != previous:
            print(f"  {path}: {state} {progress}/{count}", flush=True)
            previous = progress
        if state == "running" and threshold <= progress < count:
            call(client, "POST", path + "/pause", status=200)
            paused = wait(client, path, max(1, deadline-monotonic()), done={"paused"},
                          failures=FAILURES | {"completed"})
            require(0 < paused["processed_trials"] < count, "Pause must preserve a nonempty incomplete prefix")
            return paused
        sleep(.2)
    raise TimeoutError(f"{path}: no mid-run checkpoint before deadline")


def check_exports(client, path, report):
    expected = [str(t["index"]) for t in report["trials"]]
    data = call(client, "GET", path + "/export/trials-csv").content
    require(data.startswith(b"\xef\xbb\xbf"), "CSV BOM missing")
    rows = list(csv.DictReader(StringIO(data.decode("utf-8-sig"))))
    require([r["candidate_index"] for r in rows] == expected, "CSV trial order differs")
    workbook = load_workbook(BytesIO(call(client, "GET", path + "/export/trials-xlsx").content),
                             read_only=True, data_only=True)
    try:
        table = workbook["Trials"].values
        header = next(table)
        column = header.index("candidate_index")
        require([str(row[column]) for row in table] == expected, "XLSX trial order differs")
        require(workbook["Research"]["B2"].value == report["input_id"], "XLSX input ID differs")
    finally:
        workbook.close()


def prepare(client, exchanges, day, trials, workers, timeout, receipt, datasets):
    records = []
    for exchange in exchanges:
        strategy = call(client, "POST", "/api/strategies", status=201, json={
            "kind": "python", "name": f"v013-load-{exchange}-{uuid4().hex[:8]}",
            "source": SOURCE, "signal_timeframe": "5m"}).json()
        payload = scenario(exchange, day, strategy)
        if datasets.get(exchange):
            payload["archive_dataset_id"] = datasets[exchange]
        body = plan(payload, trials, workers, timeout)
        print(f"Load: {exchange}, {trials} trials, {workers} workers; strategy={strategy['id']}", flush=True)
        started = monotonic()
        baseline = start(client, body)
        done, report = completed(client, baseline, trials, timeout)
        baseline_wall = round(monotonic()-started, 3)
        check_exports(client, baseline, report)
        frozen = digest(call(client, "GET", baseline + "/export/input").json())

        interrupted = start(client, body)
        paused = pause_after_progress(client, interrupted, trials, workers, timeout)
        count = paused["processed_trials"]
        prefix = checkpoint(client, interrupted, count)
        require(prefix == report["trials"][:count], "Paused prefix differs from baseline")
        require(digest(call(client, "GET", interrupted + "/export/input").json()) == frozen,
                "Frozen input differs between independent jobs")
        require(client.get(interrupted + "/report").status_code == 409, "Partial results must not masquerade as final report")
        records.append({"exchange": exchange, "strategy_id": strategy["id"], "trials": trials, "workers": workers,
                        "baseline": baseline.split("/")[-1], "paused": interrupted.split("/")[-1],
                        "prefix_count": count, "prefix_sha256": digest(prefix), "input_sha256": frozen,
                        "report_sha256": digest(report), "baseline_wall_seconds": baseline_wall,
                        "baseline_active_ms": done["research_elapsed_ms"]})
        print(f"PASS: {exchange} baseline {trials}/{trials} in {baseline_wall}s; paused {count}/{trials}", flush=True)
    with receipt.open("x", encoding="utf-8") as file:
        json.dump({"format": 1, "records": records}, file, indent=2)
        file.write("\n")
    print(f"PASS: prepare; receipt={receipt}; restart backend and PostgreSQL before verify", flush=True)


def verify(client, receipt, timeout):
    raw = json.loads(receipt.read_text(encoding="utf-8"))
    require(raw.get("format") == 1 and raw.get("records"), "Missing or unsupported receipt")
    for record in raw["records"]:
        count, trials = record["prefix_count"], record["trials"]
        baseline = ROOT + "/" + record["baseline"]
        path = ROOT + "/" + record["paused"]
        _, reference = completed(client, baseline, trials, timeout)
        require(digest(reference) == record["report_sha256"], "Baseline report changed after restart")
        for job_path in (baseline, path):
            require(digest(call(client, "GET", job_path + "/export/input").json()) == record["input_sha256"],
                    "Frozen input changed after restart")
        job = call(client, "GET", path).json()
        require(job["status"] in {"paused", "queued", "running", "reporting", "completed"}, "Persisted job unavailable")
        require(job["processed_trials"] >= count, "Committed prefix lost")
        # Paused jobs must contain exactly the original committed prefix.
        # Completed jobs can be checked after a previous verify attempt.
        if job["status"] == "paused":
            require(job["processed_trials"] == count, "Paused progress changed")
            prefix = checkpoint(client, path, count)
            require(digest(prefix) == record["prefix_sha256"], "Persisted checkpoint changed")
            call(client, "POST", path + "/resume", status=200)
        done, report = completed(client, path, trials, timeout)
        require(digest(report["trials"][:count]) == record["prefix_sha256"], "Paused prefix changed in final result")
        require(report == reference, "Resumed report differs from uninterrupted reference")
        check_exports(client, path, report)
        # Re-execute the exact chosen candidate on the stored input.
        candidate = next(t for t in report["trials"] if t["index"] == report["ranking"][0])
        key = call(client, "POST", path + f"/trials/{candidate['index']}/backtest", status=202).json()["id"]
        backtest = "/api/backtests/" + key
        wait(client, backtest, timeout, done={"completed"}, failures=FAILURES)
        full = call(client, "GET", backtest + "/report").json()
        require(full["metadata"]["run_id"] == candidate["run_id"] and
                full["metadata"]["input_id"] == candidate["scenario"]["input_id"] and
                Decimal(full["statistics"]["return_pct"]) == Decimal(candidate["return_pct"]),
                "Exact candidate replay differs")
        print(f"PASS: {record['exchange']} {trials}/{trials}; original {count} checkpoints unchanged; "
              f"equal reports, CSV/XLSX and exact Backtest; active seconds "
              f"baseline={record['baseline_active_ms']/1000:.3f}, resumed={done['research_elapsed_ms']/1000:.3f}", flush=True)
    print("PASS: v0.13.0 restart/load acceptance; no real orders", flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("phase", choices=("prepare", "verify"))
    parser.add_argument("--exchange", choices=("both", "moex", "bybit"), default="both")
    parser.add_argument("--date", type=date.fromisoformat, default=date(2025, 12, 1))
    parser.add_argument("--trials", type=int, default=40, help="16–256; default crosses old 32-trial limit")
    parser.add_argument("--workers", type=int, default=2, choices=range(1, 9))
    parser.add_argument("--timeout", type=int, default=1800)
    parser.add_argument("--receipt", type=Path, default=RECEIPT)
    parser.add_argument("--moex-dataset", help="Optional frozen SBER dataset covering warmup and test")
    parser.add_argument("--bybit-dataset", help="Optional frozen BTCUSDT dataset covering warmup and test")
    parser.add_argument("--port", type=int, default=8000)
    args = parser.parse_args()
    if not 16 <= args.trials <= 256 or not 60 <= args.timeout <= 3600 or not 1 <= args.port <= 65535:
        parser.error("Choose 16–256 trials, 60–3600 seconds, and a valid port")
    if args.phase == "prepare" and args.trials < 4*args.workers:
        parser.error("Choose at least four waves of trials for a meaningful mid-run pause")
    if args.date >= datetime.now(UTC).date():
        parser.error("Choose a completed UTC day")
    if args.phase == "prepare" and args.receipt.exists():
        parser.error("Receipt already exists; choose a fresh --receipt path")
    exchanges = ("moex", "bybit") if args.exchange == "both" else (args.exchange,)
    with httpx.Client(base_url=f"http://127.0.0.1:{args.port}", timeout=180, trust_env=False) as client:
        wait_for_services(client, 60, require_projects=False)
        if args.phase == "prepare":
            caps = call(client, "GET", "/api/strategies/capabilities").json()
            require(args.workers <= caps["python_parallel_limit"], "Increase operator worker limit first")
            prepare(client, exchanges, args.date, args.trials, args.workers, args.timeout, args.receipt,
                    {"moex": args.moex_dataset, "bybit": args.bybit_dataset})
        else:
            verify(client, args.receipt, args.timeout)


if __name__ == "__main__":
    main()
