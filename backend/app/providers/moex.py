import re
from datetime import UTC, datetime, timedelta
from decimal import Decimal, InvalidOperation
from zoneinfo import ZoneInfo

import httpx

from app.models.market import Candle, Exchange, Timeframe
from app.providers.base import CandleBatch, Instrument, ProviderError, merge_candle

MSK = ZoneInfo("Europe/Moscow")
MARKETS = {"shares": "stock/markets/shares/boards/TQBR",
           "futures": "futures/markets/forts/boards/RFUD"}
INTERVALS = {Timeframe.M1: 1, Timeframe.M5: 1, Timeframe.M15: 1,
             Timeframe.M30: 1, Timeframe.H1: 60, Timeframe.H4: 60,
             Timeframe.D1: 24, Timeframe.W1: 7, Timeframe.MONTH: 31}
AGGREGATE = {Timeframe.M5: 5, Timeframe.M15: 15,
             Timeframe.M30: 30, Timeframe.H4: 240}


def aggregate(candles: list[Candle], minutes: int, start: datetime,
              end: datetime) -> list[Candle]:
    groups: dict[datetime, list[Candle]] = {}
    for candle in sorted(candles, key=lambda x: x.open_time):
        local = candle.open_time.astimezone(MSK)
        midnight = local.replace(hour=0, minute=0, second=0, microsecond=0)
        minute = local.hour * 60 + local.minute
        bucket = midnight + timedelta(minutes=minute // minutes * minutes)
        groups.setdefault(bucket, []).append(candle)
    output = []
    for bucket, rows in sorted(groups.items()):
        closed = bucket + timedelta(minutes=minutes)
        if bucket >= start and closed <= end:
            output.append(Candle(
                open_time=bucket.astimezone(UTC), close_time=closed.astimezone(UTC),
                open=rows[0].open, close=rows[-1].close,
                high=max(x.high for x in rows), low=min(x.low for x in rows),
                volume=sum(x.volume for x in rows),
            ))
    return output


class MoexProvider:
    def __init__(self, client: httpx.AsyncClient):
        self.client = client

    def _path(self, market: str) -> str:
        if market not in MARKETS:
            raise ValueError("Unsupported MOEX market")
        return "/iss/engines/" + MARKETS[market]

    async def _rows(self, path: str, block: str, params: dict) -> list[dict]:
        output = []
        previous = None
        for _ in range(1000):
            try:
                response = await self.client.get(path, params={
                    **params, "iss.meta": "off", "iss.only": block, "start": len(output),
                })
                response.raise_for_status()
                table = response.json()[block]
                rows = table["data"]
                if not rows:
                    return output
                if block == "securities":
                    return [dict(zip(table["columns"], row, strict=True)) for row in rows]
                if rows == previous:
                    raise ProviderError("MOEX pagination did not advance")
                previous = rows
                output.extend(dict(zip(table["columns"], row, strict=True)) for row in rows)
            except httpx.HTTPStatusError as exc:
                raise ProviderError(f"MOEX HTTP {exc.response.status_code}: {exc.request.url.host}") from exc
            except httpx.RequestError as exc:
                cause = exc
                details = []
                seen = set()
                while cause is not None and id(cause) not in seen:
                    seen.add(id(cause))
                    detail = f"{type(cause).__name__}: {cause}"
                    if detail not in details:
                        details.append(detail)
                    cause = cause.__cause__ or cause.__context__
                raise ProviderError(
                    f"MOEX connection error ({type(exc).__name__}), "
                    f"block={block}, offset={len(output)}, host={exc.request.url.host}: "
                    + " / ".join(details)
                ) from exc
            except (ValueError, KeyError, TypeError) as exc:
                raise ProviderError(f"MOEX invalid {block} response ({type(exc).__name__}): {exc}") from exc
        raise ProviderError("MOEX pagination limit exceeded")

    async def futures_limits(self, symbol: str):
        if not re.fullmatch(r"[A-Za-z0-9_.-]+", symbol):
            raise ProviderError("Invalid MOEX symbol")
        rows = await self._rows(self._path("futures") + f"/securities/{symbol.upper()}.json",
                                "securities", {})
        try:
            row = next(r for r in rows if r["SECID"] == symbol.upper())
            tick = Decimal(str(row["MINSTEP"]))
            value = Decimal(str(row["STEPPRICE"]))
            margin = Decimal(str(row["INITIALMARGIN"]))
            if any(not x.is_finite() or x <= 0 for x in (tick,value,margin)):
                raise ValueError("Invalid futures specification")
            return dict(quantity_step=Decimal(1), min_quantity=Decimal(1),
                        price_step=tick, tick_value=value, contract_margin=margin,
                        max_leverage=Decimal(5), leverage_step=Decimal(1), min_notional=Decimal(0))
        except (StopIteration, KeyError, ValueError, TypeError, InvalidOperation) as exc:
            raise ProviderError("Current RFUD futures GO/tick specification unavailable") from exc

    async def share_limits(self, symbol: str):
        if not re.fullmatch(r"[A-Za-z0-9_.-]+", symbol):
            raise ProviderError("Invalid MOEX symbol")
        rows = await self._rows(self._path("shares") + f"/securities/{symbol.upper()}.json",
                                "securities", {})
        try:
            row = next(r for r in rows if r["SECID"] == symbol.upper())
            if row.get("CURRENCYID") not in ("SUR", "RUB"):
                raise ValueError("Only RUB shares supported")
            lot, tick = Decimal(str(row["LOTSIZE"])), Decimal(str(row["MINSTEP"]))
            if not lot.is_finite() or not tick.is_finite() or lot <= 0 or lot % 1 or tick <= 0:
                raise ValueError("Invalid lot or tick size")
            return dict(quantity_step=lot, min_quantity=lot, price_step=tick,
                        max_leverage=Decimal(1), leverage_step=Decimal(1), min_notional=Decimal(0))
        except (StopIteration, KeyError, ValueError, TypeError, InvalidOperation) as exc:
            raise ProviderError("Current RUB TQBR share specification unavailable") from exc

    async def get_instruments(self, market: str) -> list[Instrument]:
        rows = await self._rows(self._path(market) + "/securities.json", "securities", {})
        return [Instrument(exchange=Exchange.MOEX, market=market,
                           symbol=row["SECID"], base_currency="",
                           quote_currency=row.get("CURRENCYID") or "",
                           tick_size=row.get("MINSTEP") or None)
                for row in rows]

    async def get_candles(self, market: str, symbol: str, timeframe: Timeframe,
                          start: datetime, end: datetime) -> list[Candle]:
        path = self._path(market)
        if timeframe == Timeframe.S30:
            raise ValueError("30s is not available for MOEX")
        if not re.fullmatch(r"[A-Za-z0-9_.-]+", symbol):
            raise ValueError("Invalid symbol")
        if start.utcoffset() is None or end.utcoffset() is None or start >= end:
            raise ValueError("Expected timezone-aware start < end")
        end = min(end, datetime.now(UTC))
        if end <= start:
            return []
        rows = await self._rows(path + f"/securities/{symbol.upper()}/candles.json",
                                "candles", {
                                    "interval": INTERVALS[timeframe],
                                    "from": start.astimezone(MSK).strftime("%Y-%m-%d %H:%M:%S"),
                                    "till": end.astimezone(MSK).strftime("%Y-%m-%d %H:%M:%S"),
                                })
        candles = {}
        duplicates = 0
        for row in rows:
            opened = datetime.fromisoformat(row["begin"]).replace(tzinfo=MSK)
            closed = datetime.fromisoformat(row["end"]).replace(tzinfo=MSK)
            # ISS intraday intervals typically end at the last inclusive second.
            interval = INTERVALS[timeframe]
            if interval in (1, 60):
                closed = max(closed + timedelta(seconds=1),
                             opened + timedelta(minutes=interval))
            else:
                # Conservative availability: do not expose higher-period OHLC early.
                if interval == 24:
                    boundary = opened.replace(hour=0, minute=0, second=0) + timedelta(days=1)
                elif interval == 7:
                    boundary = opened.replace(hour=0, minute=0, second=0) + timedelta(
                        days=7 - opened.weekday())
                else:
                    boundary = opened.replace(year=opened.year + (opened.month == 12),
                                              month=opened.month % 12 + 1, day=1,
                                              hour=0, minute=0, second=0)
                closed = max(boundary, closed)
            if start <= opened and closed <= end:
                duplicates += merge_candle(candles, Candle(open_time=opened.astimezone(UTC),
                                         close_time=closed.astimezone(UTC),
                                         open=row["open"], high=row["high"], low=row["low"],
                                         close=row["close"], volume=row["volume"]))
        result = [candles[key] for key in sorted(candles)]
        if timeframe in AGGREGATE:
            return aggregate(result, AGGREGATE[timeframe], start, end)
        return CandleBatch(result, duplicate_count=duplicates)
