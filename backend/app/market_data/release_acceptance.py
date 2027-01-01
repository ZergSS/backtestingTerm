"""v0.12.0 deployed acceptance with a receipt for restart verification.

Prepare refreshes a single completed UTC day for each selected exchange,
runs existing archive smokes, and records the exact immutable IDs and report
hashes. Verify reads those IDs without creating jobs or fetching providers.
"""
import argparse
import json
from datetime import UTC, date, datetime, time
from pathlib import Path
from tempfile import TemporaryDirectory
from zipfile import ZipFile

import httpx

from app.market_data import dataset_smoke, dataset_transfer_smoke, download_smoke, quality_smoke
from app.market_data.datasets import identity
from app.market_data.download_smoke import call, wait_ready

ROOT = "/api/market/archive/datasets"


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def capture(client, refs):
    dataset_id = refs["dataset_id"]
    path = ROOT+"/"+dataset_id
    manifest = call(client, "GET", path)
    require(manifest["id"] == dataset_id, "Dataset ID changed")
    ins = manifest["instrument"]
    start = datetime.combine(date.fromisoformat(manifest["start_day"]), time.min, tzinfo=UTC)
    end = datetime.combine(date.fromisoformat(manifest["end_day"]), time.min, tzinfo=UTC)
    require((end-start).days == 1, "Release receipt must reference one UTC day")
    chart = call(client, "GET", f"/api/market/{ins['exchange']}/candles", params={
        "market": ins["market"], "symbol": ins["symbol"], "timeframe": "1m",
        "start": start.isoformat(), "end": end.isoformat(), "archive_dataset_id": dataset_id})
    count = sum(r["row_count"] for r in manifest["days"])
    require(count > 0 and len(chart) == count, "Offline chart count differs from frozen manifest")
    with TemporaryDirectory() as temporary:
        target = Path(temporary)/"dataset.zip"
        with client.stream("GET", path+"/export") as response:
            response.raise_for_status()
            with target.open("wb") as stream:
                for chunk in response.iter_bytes():
                    stream.write(chunk)
        with ZipFile(target) as bundle:
            require(bundle.testzip() is None, "Dataset ZIP CRC failed")
            portable = json.loads(bundle.read("manifest.json"))
        require(portable["dataset_id"] == dataset_id, "Exported dataset ID changed")
    backtests = [call(client, "GET", f"/api/backtests/{key}/report") for key in refs["backtest_ids"]]
    require(len(backtests) == 2 and backtests[0] == backtests[1], "Repeated Backtest reports differ")
    optimization = call(client, "GET", f"/api/optimizations/{refs['optimization_id']}/report")
    input_id = backtests[0]["metadata"]["input_id"]
    require(input_id == optimization["input_id"], "Optimization input differs")
    return {"refs": refs, "exchange": ins["exchange"], "symbol": ins["symbol"],
            "date": start.date().isoformat(), "candles": count,
            "manifest_sha256": identity(manifest), "chart_sha256": identity(chart),
            "bundle_sha256": portable["bundle_sha256"], "input_id": input_id,
            "report_sha256": identity(backtests[0]), "optimization_sha256": identity(optimization)}


def prepare(client, exchanges, day, timeout, receipt, archived_only):
    records = []
    for exchange in exchanges:
        if not archived_only:
            download_smoke.check(client, exchange, day, timeout)
        quality_smoke.check(client, exchange, day)
        refs = dataset_smoke.check(client, exchange, day, timeout)
        with TemporaryDirectory() as folder:
            dataset_transfer_smoke.check(client, exchange, day, Path(folder))
        record = capture(client, refs)
        records.append(record)
        print(f"PASS: recorded {exchange}/{record['symbol']}; {record['candles']} candles; "
              f"dataset={refs['dataset_id']}; input={record['input_id']}", flush=True)
    # Do not publish a success receipt until every selected acceptance passes.
    receipt.write_text(json.dumps({"format": 1, "refreshed": not archived_only,
                                  "records": records}, indent=2)+"\n", encoding="utf-8")
    print(f"PASS: prepare; receipt={receipt}; restart backend and PostgreSQL before verify", flush=True)


def verify(client, receipt):
    raw = json.loads(receipt.read_text(encoding="utf-8"))
    require(raw.get("format") == 1 and raw.get("records"), "Missing or unsupported receipt")
    for record in raw["records"]:
        current = capture(client, record["refs"])
        require(current == record, f"Persisted data or report differs for {record['exchange']}")
        print(f"PASS: persisted {record['exchange']}/{record['symbol']}; {record['candles']} candles; "
              "identical dataset, chart, ZIP manifest, Backtest and optimization hashes", flush=True)
    print("PASS: restart verification; read-only API, no exchange requests or real orders", flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("phase", choices=("prepare", "verify"))
    parser.add_argument("--base-url", default="http://127.0.0.1:8000")
    parser.add_argument("--exchange", choices=("both", "moex", "bybit"), default="both")
    parser.add_argument("--date", type=date.fromisoformat, default=date(2025,12,1))
    parser.add_argument("--timeout", type=float, default=600)
    parser.add_argument("--receipt", type=Path, default=Path("/tmp/zergs-v012-receipt.json"))
    parser.add_argument("--archived-only", action="store_true", help="Skip real refresh; requires existing blocks")
    args = parser.parse_args()
    if args.date >= datetime.now(UTC).date() or not 1 <= args.timeout <= 3600:
        parser.error("Choose completed UTC day and timeout in [1,3600]")
    if args.phase == "prepare" and args.receipt.exists():
        parser.error("Receipt already exists; choose a fresh --receipt path")
    exchanges = ("moex", "bybit") if args.exchange == "both" else (args.exchange,)
    with httpx.Client(base_url=args.base_url, timeout=180, trust_env=False) as client:
        wait_ready(client, 60)
        if args.phase == "prepare":
            prepare(client, exchanges, args.date, args.timeout, args.receipt, args.archived_only)
        else:
            verify(client, args.receipt)


if __name__ == "__main__":
    main()
