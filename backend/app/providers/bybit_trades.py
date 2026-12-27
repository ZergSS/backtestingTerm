"""Daily public Bybit linear trade archives; no synthetic sub-minute prices."""
import asyncio
import csv
import gzip
import io
import re
import tempfile
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from math import isfinite

import httpx

from app.models.market import Candle
from app.providers.base import ProviderError


def aggregate_trades(file, day: datetime) -> list[Candle]:
    buckets = {}
    lower = int(day.timestamp())
    upper = lower + 86400
    with gzip.GzipFile(fileobj=file) as compressed:
        reader = csv.DictReader(io.TextIOWrapper(compressed, encoding="utf-8-sig"))
        if not {"timestamp", "price", "size"} <= set(reader.fieldnames or []):
            raise ValueError("Unexpected Bybit archive columns")
        for index, row in enumerate(reader):
            stamp = Decimal(row["timestamp"])
            price, size = float(row["price"]), float(row["size"])
            if not lower <= stamp < upper:
                raise ValueError("Trade timestamp outside archive day")
            if not isfinite(price) or not isfinite(size) or price <= 0 or size <= 0:
                raise ValueError("Invalid archive trade")
            bucket = int(stamp) // 30 * 30
            order = (stamp, index)
            if bucket not in buckets:
                buckets[bucket] = [order, order, price, price, price, price, size]
            else:
                bar = buckets[bucket]
                if order < bar[0]:
                    bar[0], bar[2] = order, price
                if order > bar[1]:
                    bar[1], bar[5] = order, price
                bar[3] = max(bar[3], price)
                bar[4] = min(bar[4], price)
                bar[6] += size
    return [Candle(open_time=datetime.fromtimestamp(t, UTC),
                   close_time=datetime.fromtimestamp(t + 30, UTC),
                   open=b[2], high=b[3], low=b[4], close=b[5], volume=b[6])
            for t, b in sorted(buckets.items())]


async def archive_candles(symbol: str, market: str, start: datetime,
                          end: datetime) -> list[Candle]:
    if market != "linear" or not re.fullmatch(r"[A-Z0-9]+USDT", symbol):
        raise ValueError("30s currently supports Bybit USDT linear contracts only")
    day = start.astimezone(UTC).replace(hour=0, minute=0, second=0, microsecond=0)
    today = datetime.now(UTC).replace(hour=0, minute=0, second=0, microsecond=0)
    result = []
    async with httpx.AsyncClient(base_url="https://public.bybit.com",
                                 timeout=httpx.Timeout(90, connect=20)) as client:
        while day < end:
            if day >= today:
                raise ProviderError("30s requires a completed UTC day in the trade archive")
            path = f"/trading/{symbol}/{symbol}{day:%Y-%m-%d}.csv.gz"
            try:
                with tempfile.TemporaryFile() as file:
                    async with client.stream("GET", path) as response:
                        if response.status_code == 404:
                            raise ProviderError(f"Bybit trade archive unavailable: {symbol} {day:%Y-%m-%d}")
                        response.raise_for_status()
                        total = 0
                        async for chunk in response.aiter_bytes():
                            total += len(chunk)
                            if total > 512 * 1024**2:
                                raise ProviderError("Trade archive exceeds 512 MiB download limit")
                            file.write(chunk)
                    file.seek(0)
                    # Keep file ownership with worker until parsing completes.
                    task = asyncio.create_task(asyncio.to_thread(aggregate_trades, file, day))
                    try:
                        rows = await asyncio.shield(task)
                    except asyncio.CancelledError:
                        await task
                        raise
                result.extend(row for row in rows if start <= row.open_time and row.close_time <= end)
            except (httpx.HTTPError, OSError, ValueError, ArithmeticError, KeyError) as exc:
                raise ProviderError(f"Invalid or unavailable Bybit trade archive {day:%Y-%m-%d}: {exc}") from exc
            day += timedelta(days=1)
    return result
