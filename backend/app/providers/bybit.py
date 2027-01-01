from datetime import UTC, datetime, timedelta

import httpx

from app.models.market import Candle, Exchange, Timeframe
from app.providers.base import CandleBatch, Instrument, ProviderError, merge_candle
from app.providers.bybit_trades import archive_candles
from app.providers.network import is_tls_failure

INTERVALS = {
    Timeframe.M1: "1", Timeframe.M5: "5", Timeframe.M15: "15",
    Timeframe.M30: "30", Timeframe.H1: "60", Timeframe.H4: "240",
    Timeframe.D1: "D", Timeframe.W1: "W", Timeframe.MONTH: "M",
}
MARKETS = {"spot", "linear", "inverse"}
KLINE_PAGE_SIZE = 1000


def candle_end(start: datetime, timeframe: Timeframe) -> datetime:
    interval = INTERVALS[timeframe]
    if interval == "M":
        return start.replace(year=start.year + (start.month == 12),
                             month=start.month % 12 + 1, day=1)
    if interval == "W":
        return start + timedelta(days=7)
    if interval == "D":
        return start + timedelta(days=1)
    return start + timedelta(minutes=int(interval))


class BybitProvider:
    def __init__(self, client: httpx.AsyncClient):
        self.client = client

    async def _get(self, path: str, params: dict) -> dict:
        # Report safe diagnostic metadata, not URLs with query strings, response
        # bodies or arbitrary upstream messages (these may contain secrets).
        endpoint = f"{self.client.base_url.host or 'unknown host'}{path}"
        try:
            response = await self.client.get(path, params=params)
            response.raise_for_status()
        except httpx.HTTPStatusError as exc:
            status = exc.response.status_code
            raise ProviderError(f"Bybit HTTP {status}, endpoint={endpoint}") from exc
        except httpx.RequestError as exc:
            reason = "TLS/certificate verification failure" if is_tls_failure(exc) else type(exc).__name__
            raise ProviderError(f"Bybit connection error ({reason}), endpoint={endpoint}") from exc

        try:
            payload = response.json()
        except (ValueError, UnicodeError) as exc:
            raise ProviderError(f"Bybit invalid JSON, endpoint={endpoint}") from exc
        if not isinstance(payload, dict) or type(payload.get("retCode")) is not int:
            raise ProviderError(f"Bybit invalid response (missing/invalid retCode), endpoint={endpoint}")
        if payload["retCode"] != 0:
            raise ProviderError(f"Bybit error {payload['retCode']}, endpoint={endpoint}")
        result = payload.get("result")
        if not isinstance(result, dict):
            raise ProviderError(f"Bybit invalid response (missing/invalid result), endpoint={endpoint}")
        return result

    async def get_instruments(self, market: str) -> list[Instrument]:
        if market not in MARKETS:
            raise ValueError("Unsupported Bybit market")
        params = {"category": market, "status": "Trading"}
        if market != "spot":
            params["limit"] = "1000"
        instruments = {}
        seen = set()
        for _ in range(100):
            result = await self._get("/v5/market/instruments-info", params)
            for row in result["list"]:
                if row.get("status") != "Trading":
                    continue
                item = Instrument(
                    exchange=Exchange.BYBIT, market=market, symbol=row["symbol"],
                    base_currency=row["baseCoin"], quote_currency=row["quoteCoin"],
                    tick_size=row.get("priceFilter", {}).get("tickSize") or None,
                )
                instruments[item.symbol] = item
            cursor = result.get("nextPageCursor")
            if market == "spot" or not cursor:
                return sorted(instruments.values(), key=lambda item: item.symbol)
            if cursor in seen:
                raise ProviderError("Repeated Bybit cursor")
            seen.add(cursor)
            params["cursor"] = cursor
        raise ProviderError("Bybit instrument pagination limit exceeded")

    async def get_candles(
        self, market: str, symbol: str, timeframe: Timeframe,
        start: datetime, end: datetime,
    ) -> list[Candle]:
        if market not in MARKETS or not symbol:
            raise ValueError("Unsupported market or empty symbol")
        if start.utcoffset() is None or end.utcoffset() is None or start >= end:
            raise ValueError("Expected timezone-aware start < end")
        if timeframe == Timeframe.S30:
            return await archive_candles(symbol.upper(), market, start, end)
        end = min(end, datetime.now(UTC))
        lower = int(start.timestamp() * 1000)
        upper = int(end.timestamp() * 1000) - 1
        candles = {}
        duplicates = 0
        while upper >= lower:
            result = await self._get("/v5/market/kline", {
                "category": market, "symbol": symbol.upper(),
                "interval": INTERVALS[timeframe], "start": lower,
                "end": upper, "limit": KLINE_PAGE_SIZE,
            })
            rows = result["list"]
            if not rows:
                break
            oldest = min(int(row[0]) for row in rows)
            for row in rows:
                opened = datetime.fromtimestamp(int(row[0]) / 1000, UTC)
                closed = candle_end(opened, timeframe)
                if start <= opened and closed <= end:
                    duplicates += merge_candle(candles, Candle(
                        open_time=opened, close_time=closed,
                        open=row[1], high=row[2], low=row[3],
                        close=row[4], volume=row[5],
                    ))
            if oldest > upper:
                raise ProviderError("Bybit candle pagination did not advance")
            upper = oldest - 1
            if len(rows) < KLINE_PAGE_SIZE:
                break
        return CandleBatch((candles[key] for key in sorted(candles)), duplicate_count=duplicates)

