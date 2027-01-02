"""Actual aggressor-side Delta from completed Bybit USDT trade archives.

Price-only candles never serve as a substitute. Delta OHLC describes the
intra-candle path of the signed trade volume, not price OHLC or CVD.
"""
import asyncio
import csv
import gzip
import io
import hashlib
import json
import os
import re
import tempfile
from collections import OrderedDict
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from math import isclose, isfinite
from time import monotonic
from pathlib import Path
from uuid import uuid4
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
MAX_DOWNLOAD_BYTES = 1024**3
MAX_TRADES = 30_000_000
MAX_DISK_DAYS = 256
MAX_CACHE_FILE = 2 * 1024**2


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


def parse_trade_delta(file, day: datetime, symbol: str, progress=None) -> dict[int, TradeDelta]:
    """Ordered trade rows, with archive order breaking equal timestamp ties."""
    lower = int(day.timestamp())
    upper = lower+86400
    result: dict[int, TradeDelta] = {}
    # Trades can arrive slightly out of timestamp order. Keep a bounded
    # reorder window, never calculate path extrema in incorrect order.
    pending: dict[int,list[tuple[Decimal,int,Decimal,str]]] = {}
    latest_bucket = lower
    def flush(bucket):
        # Avoid allocating several Decimal/dataclass instances per trade.
        ask = bid = net = high = low = Decimal(0)
        for _,_,size,side in sorted(pending.pop(bucket)):
            if side=="Buy":
                ask += size
                net += size
                if net>high:
                    high=net
            else:
                bid += size
                net -= size
                if net<low:
                    low=net
        result[bucket] = TradeDelta(ask,bid,high,low)
    with gzip.GzipFile(fileobj=file) as compressed:
        reader = csv.reader(io.TextIOWrapper(compressed, encoding="utf-8-sig"))
        header = next(reader,[])
        if not {"timestamp", "size", "side"} <= set(header):
            raise ValueError("Trade archive does not contain aggressor side")
        ti,si,di = (header.index(k) for k in ("timestamp","size","side"))
        sym = header.index("symbol") if "symbol" in header else None
        for i,row in enumerate(reader):
            if i>=MAX_TRADES:
                raise ValueError("Trade archive exceeds record limit")
            if len(row)!=len(header):
                raise ValueError("Invalid trade archive row")
            stamp, size, side = Decimal(row[ti]), Decimal(row[si]), row[di]
            if not stamp.is_finite() or not lower<=stamp<upper:
                raise ValueError("Trade archive timestamps invalid or unordered")
            if not size.is_finite() or size<=0 or side not in ("Buy","Sell"):
                raise ValueError("Invalid size or aggressor side in trade archive")
            if sym is not None and row[sym]!=symbol:
                raise ValueError("Wrong trade archive symbol")
            bucket = int(stamp)//BASE_SECONDS*BASE_SECONDS
            if bucket in result:
                raise ValueError("Trade archive exceeds timestamp reorder window")
            if bucket>latest_bucket:
                latest_bucket=bucket
                for old in sorted(pending):
                    if old<latest_bucket-120:
                        flush(old)
            records = pending.setdefault(bucket,[])
            if len(records)>=250_000:
                raise ValueError("Trade archive exceeds per-bucket record limit")
            records.append((stamp,i,size,side))
            if progress and i%100_000==0:
                progress({"phase":"parsing","rows":i,"bytes":file.tell()})
        for bucket in sorted(pending):
            flush(bucket)
    return result


async def download_trade_delta(symbol: str, day: datetime, progress=None) -> dict[int, TradeDelta]:
    path = f"/trading/{symbol}/{symbol}{day:%Y-%m-%d}.csv.gz"
    try:
        async with httpx.AsyncClient(base_url="https://public.bybit.com",
                                     timeout=httpx.Timeout(90,connect=20),verify=bybit_verify()) as client:
            with tempfile.TemporaryFile() as file:
                if progress:
                    progress({"phase":"connecting"})
                async with client.stream("GET",path) as response:
                    response.raise_for_status()
                    size = 0
                    total = response.headers.get("content-length")
                    total = int(total) if total and total.isdigit() else None
                    if progress:
                        progress({"phase":"downloading","bytes":0,"total":total})
                    last_report=0
                    async for chunk in response.aiter_bytes():
                        size += len(chunk)
                        if size>MAX_DOWNLOAD_BYTES:
                            raise ValueError("Trade archive exceeds download limit")
                        file.write(chunk)
                        if progress and size-last_report>=1024**2:
                            progress({"phase":"downloading","bytes":size,"total":total})
                            last_report=size
                file.seek(0)
                if progress:
                    progress({"phase":"parsing","bytes":0,"total":size,"rows":0})
                loop=asyncio.get_running_loop()
                def report(update):
                    if progress:
                        loop.call_soon_threadsafe(progress,{**update,"total":size})
                task = asyncio.create_task(asyncio.to_thread(parse_trade_delta,file,day,symbol,report))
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


class DeltaDiskCache:
    """Disposable, versioned cache of exact 30-second aggregates (not raw trades)."""
    def __init__(self,directory: str | Path):
        self.directory=Path(directory)

    def path(self,symbol,day):
        return self.directory/(hashlib.sha256(f"v1|{symbol}|{day:%Y-%m-%d}".encode()).hexdigest()+".json")

    def get(self,symbol,day):
        path=self.path(symbol,day)
        try:
            if path.stat().st_size>MAX_CACHE_FILE:
                raise ValueError("Delta cache too large")
            outer=json.loads(path.read_text())
            payload=outer["payload"]
            raw=json.dumps(payload,separators=(",",":"),sort_keys=True).encode()
            if hashlib.sha256(raw).hexdigest()!=outer["sha256"] or payload["symbol"]!=symbol or payload["day"]!=day.isoformat():
                raise ValueError("Invalid Delta cache identity or checksum")
            result={}
            lower=int(day.timestamp())
            for stamp,*values in payload["rows"]:
                if type(stamp) is not int or stamp%BASE_SECONDS or not lower<=stamp<lower+86400 or stamp in result or len(values)!=4:
                    raise ValueError("Invalid Delta cache interval")
                d=TradeDelta(*(Decimal(v) for v in values))
                if not all(v.is_finite() for v in (d.ask,d.bid,d.high,d.low)) or min(d.ask,d.bid)<0 or not d.low<=min(0,d.close)<=max(0,d.close)<=d.high or d.high>d.ask or d.low< -d.bid:
                    raise ValueError("Invalid Delta cache values")
                result[stamp]=d
            os.utime(path,None)
            return result
        except (OSError,ValueError,TypeError,KeyError,ArithmeticError):
            return None

    def put(self,symbol,day,rows):
        path=self.path(symbol,day)
        tmp=path.with_name(uuid4().hex+".tmp")
        try:
            self.directory.mkdir(parents=True,exist_ok=True)
            payload={"symbol":symbol,"day":day.isoformat(),"rows":[[t,str(d.ask),str(d.bid),str(d.high),str(d.low)] for t,d in sorted(rows.items())]}
            raw=json.dumps(payload,separators=(",",":"),sort_keys=True).encode()
            tmp.write_text(json.dumps({"payload":payload,"sha256":hashlib.sha256(raw).hexdigest()},separators=(",",":")))
            os.replace(tmp,path)
            files=sorted(self.directory.glob("*.json"),key=lambda p:p.stat().st_mtime,reverse=True)
            for old in files[MAX_DISK_DAYS:]:
                old.unlink(missing_ok=True)
        except OSError:
            pass
        finally:
            try: tmp.unlink(missing_ok=True)
            except OSError: pass


class DeltaArchive:
    """Deduplicate day jobs, up to two concurrent downloads, bounded caches."""
    def __init__(self,directory=None):
        self.days: OrderedDict[tuple[str,datetime],dict[int,TradeDelta]] = OrderedDict()
        self.lock = asyncio.Lock()
        self.slots=asyncio.Semaphore(2)
        self.jobs={}
        self.progress={}
        self.disk=DeltaDiskCache(directory) if directory else None
        self.failures: OrderedDict[tuple[str,datetime],tuple[float,str]] = OrderedDict()

    def status(self,symbol):
        return [{"day":day.date().isoformat(),**state} for (ticker,day),state in self.progress.items() if ticker==symbol]

    async def close(self):
        jobs=list(self.jobs.values())
        for job in jobs:
            job.cancel()
        if jobs:
            await asyncio.gather(*jobs,return_exceptions=True)

    async def _load(self,key):
        symbol,day=key
        try:
            async with self.slots:
                def progress(state):
                    if key in self.progress:
                        self.progress[key]=state
                progress({"phase":"cache"})
                rows=await asyncio.to_thread(self.disk.get,symbol,day) if self.disk else None
                if rows is None:
                    rows=await download_trade_delta(symbol,day,progress)
                    if self.disk:
                        await asyncio.to_thread(self.disk.put,symbol,day,rows)
                self.days[key]=rows
                self.days.move_to_end(key)
                while len(self.days)>MAX_CACHE_DAYS:
                    self.days.popitem(last=False)
                self.failures.pop(key,None)
                return rows
        except ProviderError as exc:
            self.failures[key]=(monotonic(),str(exc))
            self.failures.move_to_end(key)
            while len(self.failures)>MAX_CACHE_DAYS:
                self.failures.popitem(last=False)
            raise
        finally:
            self.progress.pop(key,None)

    async def get(self,symbol: str,day: datetime) -> dict[int,TradeDelta]:
        key=symbol,day
        if key in self.days:
            self.days.move_to_end(key)
            return self.days[key]
        async with self.lock:
            if key in self.days:
                return self.days[key]
            failure=self.failures.get(key)
            if failure and monotonic()-failure[0]<60:
                raise ProviderError(failure[1])
            job=self.jobs.get(key)
            if job is None:
                if len(self.jobs)>=16:
                    raise ProviderError("Очередь загрузки Delta заполнена")
                self.progress[key]={"phase":"queued"}
                job=asyncio.create_task(self._load(key))
                self.jobs[key]=job
                def done(task):
                    self.jobs.pop(key,None)
                    self.progress.pop(key,None)
                    if not task.cancelled():
                        task.exception()
                job.add_done_callback(done)
        # One disconnected browser must not cancel work shared by other clients.
        return await asyncio.shield(job)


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
