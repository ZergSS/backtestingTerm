"""Actual aggressor-side Delta from completed Bybit USDT trade archives.

Price-only candles never serve as a substitute. Delta OHLC describes the
intra-candle path of the signed trade volume, not price OHLC or CVD.
"""
import asyncio
import csv
import gzip
import io
import re
import tempfile
from collections import OrderedDict
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from math import isclose, isfinite
from time import monotonic
from typing import Annotated

import httpx
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator

from app.models.market import Exchange
from app.providers.base import ProviderError
from app.providers.network import bybit_verify

DAY = timedelta(days=1)
MAX_DAYS = 7
MAX_CACHE_DAYS = 32
BASE_SECONDS = 30
MAX_DOWNLOAD_BYTES = 512 * 1024**2
MAX_TRADES = 10_000_000


@dataclass(frozen=True, slots=True)
class TradeDelta:
    ask: Decimal = Decimal(0)
    bid: Decimal = Decimal(0)
    high: Decimal = Decimal(0)
    low: Decimal = Decimal(0)

    @property
    def close(self):
        return self.ask-self.bid

    def append(self, other: "TradeDelta") -> "TradeDelta":
        # Each component begins at zero; shift its extremes by the previous close.
        return TradeDelta(self.ask+other.ask, self.bid+other.bid,
                          max(self.high, self.close+other.high),
                          min(self.low, self.close+other.low))

    def json(self):
        result = {k: float(v) for k,v in (
            ("ask", self.ask), ("bid", self.bid), ("open", Decimal(0)),
            ("high", self.high), ("low", self.low), ("close", self.close))}
        if not all(isfinite(x) for x in result.values()):
            raise ValueError("Nonfinite trade volume")
        return result


def utc_day(value: datetime) -> datetime:
    return value.astimezone(UTC).replace(hour=0, minute=0, second=0, microsecond=0)


def parse_trade_delta(file, day: datetime, symbol: str) -> dict[int, TradeDelta]:
    """Ordered trade rows, with archive order breaking equal timestamp ties."""
    lower = int(day.timestamp())
    upper = lower+86400
    result: dict[int, TradeDelta] = {}
    # Trades can arrive slightly out of timestamp order. Keep a bounded
    # reorder window, never calculate path extrema in incorrect order.
    pending: dict[int,list[tuple[Decimal,int,Decimal,str]]] = {}
    latest_bucket = lower
    def flush(bucket):
        total = TradeDelta()
        for _,_,size,side in sorted(pending.pop(bucket)):
            trade = TradeDelta(ask=size,high=size) if side=="Buy" else TradeDelta(bid=size,low=-size)
            total = total.append(trade)
        result[bucket] = total
    with gzip.GzipFile(fileobj=file) as compressed:
        reader = csv.DictReader(io.TextIOWrapper(compressed, encoding="utf-8-sig"))
        if not {"timestamp", "size", "side"} <= set(reader.fieldnames or []):
            raise ValueError("Trade archive does not contain aggressor side")
        for i,row in enumerate(reader):
            if i>=MAX_TRADES:
                raise ValueError("Trade archive exceeds record limit")
            stamp, size, side = Decimal(row["timestamp"]), Decimal(row["size"]), row["side"]
            if not stamp.is_finite() or not lower<=stamp<upper:
                raise ValueError("Trade archive timestamps invalid or unordered")
            if not size.is_finite() or size<=0 or side not in ("Buy","Sell"):
                raise ValueError("Invalid size or aggressor side in trade archive")
            if row.get("symbol",symbol)!=symbol:
                raise ValueError("Wrong trade archive symbol")
            bucket = int(stamp)//BASE_SECONDS*BASE_SECONDS
            if bucket in result:
                raise ValueError("Trade archive exceeds timestamp reorder window")
            latest_bucket = max(bucket,latest_bucket)
            for old in sorted(pending):
                if old<latest_bucket-120:
                    flush(old)
            records = pending.setdefault(bucket,[])
            if len(records)>=250_000:
                raise ValueError("Trade archive exceeds per-bucket record limit")
            records.append((stamp,i,size,side))
        for bucket in sorted(pending):
            flush(bucket)
    return result


async def download_trade_delta(symbol: str, day: datetime) -> dict[int, TradeDelta]:
    path = f"/trading/{symbol}/{symbol}{day:%Y-%m-%d}.csv.gz"
    try:
        async with httpx.AsyncClient(base_url="https://public.bybit.com",
                                     timeout=httpx.Timeout(90,connect=20),verify=bybit_verify()) as client:
            with tempfile.TemporaryFile() as file:
                async with client.stream("GET",path) as response:
                    response.raise_for_status()
                    size = 0
                    async for chunk in response.aiter_bytes():
                        size += len(chunk)
                        if size>MAX_DOWNLOAD_BYTES:
                            raise ValueError("Trade archive exceeds download limit")
                        file.write(chunk)
                file.seek(0)
                task = asyncio.create_task(asyncio.to_thread(parse_trade_delta,file,day,symbol))
                try:
                    return await asyncio.shield(task)
                except asyncio.CancelledError:
                    await task
                    raise
    except (httpx.HTTPError,OSError,ValueError,ArithmeticError,KeyError) as exc:
        # Never turn an incomplete/failed day into zero volume.
        detail = str(exc) if isinstance(exc, ValueError) else (
            f"HTTP {exc.response.status_code}" if isinstance(exc,httpx.HTTPStatusError) else type(exc).__name__)
        raise ProviderError(f"Архив сделок {symbol} {day:%Y-%m-%d}: {detail}") from exc


class DeltaArchive:
    """Bounded process cache; one archive download at a time."""
    def __init__(self):
        self.days: OrderedDict[tuple[str,datetime],dict[int,TradeDelta]] = OrderedDict()
        self.lock = asyncio.Lock()
        self.failures: OrderedDict[tuple[str,datetime],tuple[float,str]] = OrderedDict()

    async def get(self,symbol: str,day: datetime) -> dict[int,TradeDelta]:
        key = symbol,day
        # Cache hits must not wait behind a different day download.
        if key in self.days:
            self.days.move_to_end(key)
            return self.days[key]
        async with self.lock:
            if key not in self.days:
                failure = self.failures.get(key)
                if failure and monotonic()-failure[0]<60:
                    raise ProviderError(failure[1])
                try:
                    self.days[key] = await download_trade_delta(symbol,day)
                except ProviderError as exc:
                    self.failures[key] = (monotonic(),str(exc))
                    self.failures.move_to_end(key)
                    while len(self.failures)>MAX_CACHE_DAYS:
                        self.failures.popitem(last=False)
                    raise
                self.failures.pop(key,None)
            self.days.move_to_end(key)
            while len(self.days)>MAX_CACHE_DAYS:
                self.days.popitem(last=False)
            return self.days[key]


class DeltaInterval(BaseModel):
    model_config = ConfigDict(extra="forbid",allow_inf_nan=False)
    open_time: AwareDatetime
    close_time: AwareDatetime
    volume: Annotated[float,Field(ge=0)]

    @model_validator(mode="after")
    def check_interval(self):
        if self.close_time<=self.open_time or any(
                t.microsecond or int(t.timestamp())%BASE_SECONDS for t in (self.open_time,self.close_time)):
            raise ValueError("Delta requires aligned closed intervals (30 seconds or longer)")
        return self


class DeltaRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    exchange: Exchange
    market: str
    symbol: str = Field(max_length=40)
    as_of: AwareDatetime
    bars: list[DeltaInterval] = Field(max_length=20_000)

    @model_validator(mode="after")
    def check_intervals(self):
        previous = None
        for row in self.bars:
            if row.close_time>self.as_of or (previous and row.open_time<previous):
                raise ValueError("Delta requires ordered closed bars")
            previous = row.close_time
        return self


async def calculate_delta(body: DeltaRequest, archive: DeltaArchive, *, now: datetime | None = None):
    if (body.exchange!=Exchange.BYBIT or body.market!="linear"
            or not re.fullmatch(r"[A-Z0-9]+USDT",body.symbol)):
        raise ValueError("Delta пока доступна только для Bybit USDT Linear с архивом сделок")
    today = utc_day(now or datetime.now(UTC))
    # Limit the total acquisition to seven UTC days. No partial intervals.
    last = next((r.close_time for r in reversed(body.bars) if r.close_time<=today),None)
    earliest = utc_day(last-timedelta(microseconds=1))-DAY*(MAX_DAYS-1) if last else today
    relevant = [row for row in body.bars if earliest<=row.open_time and row.close_time<=today]
    days = set()
    for row in relevant:
        day = utc_day(row.open_time)
        while day<row.close_time:
            days.add(day)
            day += DAY
    loaded = {}
    errors = []
    failed_days = {}
    for day in sorted(days,reverse=True):
        try:
            loaded[day] = await archive.get(body.symbol,day)
        except ProviderError as exc:
            errors.append(str(exc))
            failed_days[day] = str(exc)
    values = []
    incomplete = 0
    for row in body.bars:
        item = {"open_time":row.open_time,"delta":None}
        if earliest<=row.open_time and row.close_time<=today:
            agg = TradeDelta()
            cursor = row.open_time
            valid = True
            while cursor<row.close_time:
                day = utc_day(cursor)
                if day not in loaded:
                    valid = False
                    item["reason"] = failed_days.get(day,"Архив сделок отсутствует")
                    break
                finish = min(day+DAY,row.close_time)
                for stamp in range(int(cursor.timestamp()),int(finish.timestamp()),BASE_SECONDS):
                    part = loaded[day].get(stamp)
                    if part is not None:
                        agg = agg.append(part)
                cursor = finish
            # Verify coverage against the corresponding exchange OHLCV volume.
            # Absence or a discrepancy is not a real zero Delta.
            if valid and isclose(float(agg.ask+agg.bid),row.volume,rel_tol=1e-8,abs_tol=1e-8):
                item["delta"] = agg.json()
            else:
                incomplete += 1
                if valid:
                    item["reason"] = f"Объём не совпадает: сделки {float(agg.ask+agg.bid):.12g}, свеча {row.volume:.12g}"
        else:
            item["reason"] = "За пределами покрытого архивом интервала"
        values.append(item)
    return {"source":"bybit_public_trades","bars":values,"errors":errors,
            "incomplete":incomplete,"limited":len(relevant)<len(body.bars),"max_days":MAX_DAYS}
