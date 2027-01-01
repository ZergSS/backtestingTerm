"""Verify ZIP transfer for already archived days via the running service."""
import argparse
from datetime import date, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from zipfile import ZipFile

import httpx

from app.market_data.dataset_smoke import ROOT
from app.market_data.download_smoke import call, wait_ready


def check(client, exchange, day, folder):
    instrument = {"exchange": exchange, "market": "shares" if exchange == "moex" else "linear",
                  "symbol": "SBER" if exchange == "moex" else "BTCUSDT", "base_timeframe": "1m"}
    period = {"instrument": instrument, "start_day": day.isoformat(),
              "end_day": (day+timedelta(days=1)).isoformat()}
    selected = call(client, "POST", ROOT, json=period)
    dataset_path = ROOT+"/"+selected["id"]
    path = folder / (exchange+".zip")
    with client.stream("GET", dataset_path+"/export") as response:
        response.raise_for_status()
        with path.open("wb") as stream:
            for chunk in response.iter_bytes():
                stream.write(chunk)
    with ZipFile(path) as archive:
        assert archive.testzip() is None
        assert "manifest.json" in archive.namelist()
    with path.open("rb") as stream:
        imported = call(client, "POST", ROOT+"/import", content=stream,
                        headers={"Content-Type": "application/zip"})
    assert imported["id"] == selected["id"]
    assert not imported["dataset_created"]
    assert imported["added_blocks"] == imported["added_calendars"] == 0
    assert imported["reused_blocks"] == sum(bool(r["block_id"]) for r in selected["days"])
    assert imported["reused_calendars"] == sum(bool(r["calendar_id"]) for r in selected["days"])
    assert call(client, "GET", dataset_path) == selected
    print(f"PASS: {exchange}/{instrument['symbol']}; {imported['row_count']} candles; "
          f"{path.stat().st_size} bytes; ID={imported['id']}; identical manifest; no changes on repeat")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-url", default="http://127.0.0.1:8000")
    parser.add_argument("--exchange", choices=("both", "moex", "bybit"), default="both")
    parser.add_argument("--date", type=date.fromisoformat, default=date(2025, 12, 1))
    args = parser.parse_args()
    with TemporaryDirectory() as temporary, httpx.Client(
        base_url=args.base_url, timeout=180, trust_env=False
    ) as client:
        wait_ready(client, 60)
        for exchange in ("moex", "bybit") if args.exchange == "both" else (args.exchange,):
            check(client, exchange, args.date, Path(temporary))
    print("PASS: dataset ZIP API round-trip; temporary downloads removed; no real orders")


if __name__ == "__main__":
    main()
