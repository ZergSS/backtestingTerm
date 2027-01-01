"""Read-only acceptance of reports for previously archived real-history days."""
import argparse
from datetime import UTC, date, datetime, timedelta

import httpx

from app.market_data.download_smoke import call, wait_ready

ROOT = "/api/market/archive/quality"


def check(client, exchange, day):
    instrument = {
        "exchange": exchange, "market": "shares" if exchange == "moex" else "linear",
        "symbol": "SBER" if exchange == "moex" else "BTCUSDT", "base_timeframe": "1m",
    }
    report = call(client, "POST", ROOT, json={
        "instrument": instrument, "start_day": day.isoformat(),
        "end_day": (day+timedelta(days=1)).isoformat(), "include_intervals": True,
    })
    if report["page_days"] != 1:
        raise RuntimeError("Quality report did not return the requested day")
    row = report["days"][0]
    if row["archive_status"] != "verified" or not row["observed_candles"]:
        raise RuntimeError(f"{exchange}: no verified archive block; run download_smoke first")
    observed = row["observed_candles"]
    missing = row["expected_missing_minutes"]
    closed = row["scheduled_closed_minutes"]
    unknown = row["unknown_minutes"]
    outside = row["outside_schedule_minutes"]
    if observed+missing+closed+unknown != 1440:
        raise RuntimeError("Minute classifications do not partition the UTC day")
    intervals = row["intervals"]
    if sum(r["end"]-r["start"] for r in intervals) != 1440-observed+outside:
        raise RuntimeError("Interval lengths disagree with minute classifications")
    if row["calendar_basis"] == "unknown" and (missing or closed):
        raise RuntimeError("Unverified calendar classified a trading pause")
    params = {} if row["calendar_id"] is None else {"calendar_id": row["calendar_id"]}
    pinned = call(client, "GET", ROOT+"/blocks/"+row["block_id"], params=params)
    for k in ("observed_candles", "expected_missing_minutes", "scheduled_closed_minutes",
              "unknown_minutes", "calendar_conflict", "calendar_id"):
        if pinned[k] != row[k]:
            raise RuntimeError("Pinned block report differs: "+k)
    observation = row["last_observation"]
    duplicates = observation["duplicate_count"] if observation else None
    print(f"PASS: {exchange}/{instrument['symbol']}; observed={observed}; "
          f"expected_missing={missing}; scheduled_closed={closed}; unknown={unknown}; "
          f"outside_schedule={outside}; basis={row['calendar_basis']}; "
          f"source_duplicates={duplicates}; block={row['block_id']}", flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-url", default="http://127.0.0.1:8000")
    parser.add_argument("--exchange", choices=("both", "moex", "bybit"), default="both")
    parser.add_argument("--date", type=date.fromisoformat, default=date(2025, 12, 1))
    args = parser.parse_args()
    if args.date >= datetime.now(UTC).date():
        parser.error("Choose a completed UTC day")
    with httpx.Client(base_url=args.base_url, timeout=30, trust_env=False) as client:
        wait_ready(client, 60)
        for exchange in ("moex", "bybit") if args.exchange == "both" else (args.exchange,):
            check(client, exchange, args.date)
    print("PASS: archive quality acceptance; read-only, no exchange calls or real orders")


if __name__ == "__main__":
    main()
