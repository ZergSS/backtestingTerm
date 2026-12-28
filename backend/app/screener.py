from datetime import UTC, datetime
from math import isfinite

import httpx

from app.providers.bybit import BybitProvider, MARKETS as BYBIT_MARKETS
from app.providers.moex import MoexProvider
from app.providers.base import ProviderError
from app.technical import ATR, RSI, RVOL, LogVolatility, Ichimoku


def number(value):
    try:
        n = float(value)
        return n if isfinite(n) else None
    except (ValueError, TypeError, OverflowError):
        return None


async def bybit_snapshot(client, market):
    if market not in BYBIT_MARKETS:
        raise ValueError("Unsupported Bybit market")
    data = await BybitProvider(client)._get("/v5/market/tickers", {"category": market})
    rows = []
    for item in data["list"]:
        price = number(item.get("lastPrice"))
        previous = number(item.get("prevPrice24h"))
        change = number(item.get("price24hPcnt"))
        rows.append({
            "symbol": item["symbol"], "name": item["symbol"],
            "price": price, "change": price - previous if price is not None and previous is not None else None,
            "change_pct": change * 100 if change is not None else None,
            "volume": number(item.get("volume24h")), "turnover": number(item.get("turnover24h")),
            "high": number(item.get("highPrice24h")), "low": number(item.get("lowPrice24h")),
            "open_interest": number(item.get("openInterest")),
            "funding_pct": number(item.get("fundingRate")) * 100 if number(item.get("fundingRate")) is not None else None,
            "currency": "USDT" if item["symbol"].endswith("USDT") else "USDC" if item["symbol"].endswith("USDC") else None,
            "quote_time": None,
        })
    return {"exchange": "bybit", "market": market, "period": "24h", "received_at": datetime.now(UTC), "rows": rows}


def table(payload, name):
    block = payload[name]
    return [dict(zip(block["columns"], row, strict=True)) for row in block["data"]]


async def moex_snapshot(client, market):
    path = MoexProvider(client)._path(market) + "/securities.json"
    try:
        response = await client.get(path, params={"iss.meta": "off", "iss.only": "securities,marketdata"})
        response.raise_for_status()
        payload = response.json()
        securities = table(payload, "securities")
        quotes = {row["SECID"]: row for row in table(payload, "marketdata")}
        rows = []
        for item in securities:
            symbol = item["SECID"]
            q = quotes.get(symbol, {})
            price = number(q.get("LAST"))
            change = number(q.get("LASTCHANGE"))
            pct = number(q.get("LASTCHANGEPRCNT"))
            # LASTCHANGE can mean change from previous trade on some boards;
            # use previous close consistently when supplied.
            prev = number(item.get("PREVPRICE"))
            if price is not None and prev is not None and prev > 0:
                change = price - prev
                pct = change / prev * 100
            else:
                change = number(q.get("CHANGE"))
                pct = number(q.get("LASTTOPREVPRICE"))
            rows.append({
                "symbol": symbol, "name": item.get("SHORTNAME") or item.get("SECNAME") or symbol,
                "price": price, "change": change, "change_pct": pct,
                "volume": number(q.get("VOLTODAY")), "turnover": number(q.get("VALTODAY")),
                "high": number(q.get("HIGH")), "low": number(q.get("LOW")),
                "open_interest": number(q.get("OPENPOSITION")), "funding_pct": None,
                "currency": item.get("CURRENCYID"), "quote_time": q.get("SYSTIME") or q.get("UPDATETIME"),
            })
        return {"exchange": "moex", "market": market, "period": "session", "received_at": datetime.now(UTC), "rows": rows}
    except (httpx.HTTPError, ValueError, KeyError, TypeError) as exc:
        raise ProviderError(f"MOEX screener response unavailable: {exc}") from exc


def technical_metrics(candles):
    """ATR/RSI Wilder 14, RVOL20, 20-bar log-return volatility (not annualized)."""
    rows = sorted(candles, key=lambda x: x.open_time)
    closes = [r.close for r in rows]
    result = dict(atr=None, atr_pct=None, rsi=None, rvol=None, volatility=None,
                  ichimoku=None, sparkline=closes[-40:], bars=len(rows),
                  as_of=rows[-1].close_time if rows else None)
    if not rows or any(c <= 0 for c in closes):
        return result
    atr_state, rsi_state = ATR(14), RSI(14)
    rvol_state, volatility_state = RVOL(20), LogVolatility(20)
    ichimoku_state = Ichimoku()
    for row in rows:
        cloud = ichimoku_state.update(row.high, row.low, row.close)
        result["atr"] = atr_state.update(row.high, row.low, row.close)
        result["rsi"] = rsi_state.update(row.close)
        result["rvol"] = rvol_state.update(row.volume)
        result["volatility"] = volatility_state.update(row.close)
    atr = result["atr"]
    result["atr_pct"] = atr/closes[-1]*100 if atr is not None else None
    # At the current bar, compare against spans calculated displacement bars ago.
    a, b = cloud.cloud_a, cloud.cloud_b
    if a is not None and b is not None:
        result["ichimoku"] = "above" if closes[-1]>max(a,b) else "below" if closes[-1]<min(a,b) else "inside"
    return result
