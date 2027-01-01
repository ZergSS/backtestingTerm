"""API/Docker acceptance with one completed real-history UTC day per exchange.

Refreshes the requested day, then submits a missing-only job and verifies
reuse of the same block. Retains the real archive data and job history.
"""
import argparse
from datetime import UTC, date, datetime, timedelta
from time import monotonic, sleep

import httpx

ROOT = "/api/market/archive/jobs"


def call(client, method, path, **kwargs):
    response = client.request(method, path, **kwargs)
    if response.is_error:
        raise RuntimeError(f"{method} {path}: HTTP {response.status_code}: {response.text[:500]}")
    return response.json()


def wait_ready(client, timeout):
    deadline = monotonic()+min(timeout, 60)
    while monotonic() < deadline:
        try:
            if client.get("/api/ready").status_code == 200 and client.get(ROOT).status_code == 200:
                return
        except httpx.TransportError:
            pass
        sleep(1)
    raise RuntimeError("Archive API not ready; check migrated backend and PostgreSQL")


def wait_job(client, job, timeout):
    path = ROOT+"/"+job["id"]
    deadline = monotonic()+timeout
    previous = None
    while monotonic() < deadline:
        row = call(client, "GET", path)
        marker = (row["status"], row["processed_days"])
        if marker != previous:
            print(f"{job['id']}: {row['status']} {row['processed_days']}/{row['total_days']}", flush=True)
            previous = marker
        if row["status"] == "completed":
            return row, call(client, "GET", path+"/days")
        if row["status"] in ("failed", "cancelled"):
            raise RuntimeError(f"{job['id']}: {row['status']}: {row.get('error') or 'cancelled'}")
        sleep(.5)
    raise TimeoutError(f"{job['id']}: still active; inspect the job or cancel through the API")


def check(client, exchange, day, timeout):
    instrument = {"exchange": exchange, "market": "shares" if exchange == "moex" else "linear",
                      "symbol": "SBER" if exchange == "moex" else "BTCUSDT", "base_timeframe": "1m"}
    body = {"instrument": instrument, "start_day": day.isoformat(),
            "end_day": (day+timedelta(days=1)).isoformat()}
    refreshed = call(client, "POST", ROOT, json={**body, "mode": "refresh"})
    first, results = wait_job(client, refreshed, timeout)
    if (first["fetched_days"] != 1 or len(results) != 1
            or results[0]["outcome"] != "fetched" or results[0]["row_count"] <= 0):
        raise RuntimeError(f"{exchange} returned no archived candles; empty is not verified coverage")
    reused = call(client, "POST", ROOT, json={**body, "mode": "missing"})
    second, same = wait_job(client, reused, timeout)
    if (second["reused_days"] != 1 or second["fetched_days"] != 0 or len(same) != 1
            or same[0]["block_id"] != results[0]["block_id"]
            or same[0]["row_count"] != results[0]["row_count"]):
        raise RuntimeError("Missing-mode job did not reuse exact archived block")
    count = same[0]["row_count"]
    print(f"PASS: {exchange}/{instrument['symbol']}, {count} observed candles, "
          f"{1440-count} absent grid minutes (not classified); block={same[0]['block_id']}; "
          "refresh and reuse; no real orders", flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-url", default="http://127.0.0.1:8000")
    parser.add_argument("--exchange", choices=("both", "bybit", "moex"), default="both")
    parser.add_argument("--date", type=date.fromisoformat, default=date(2025, 12, 1))
    parser.add_argument("--timeout", type=float, default=600)
    args = parser.parse_args()
    if args.date >= datetime.now(UTC).date() or not 1 <= args.timeout <= 3600:
        parser.error("Choose a completed UTC day and timeout in [1,3600]")
    with httpx.Client(base_url=args.base_url, timeout=15, trust_env=False) as client:
        wait_ready(client, args.timeout)
        for exchange in ("moex", "bybit") if args.exchange == "both" else (args.exchange,):
            check(client, exchange, args.date, args.timeout)
    print("PASS: archive download acceptance; archive blocks and jobs retained", flush=True)


if __name__ == "__main__":
    main()
