from datetime import UTC, datetime
from math import isfinite

import httpx

from app.providers.bybit import BybitProvider, MARKETS as BYBIT_MARKETS
from app.providers.moex import MoexProvider
from app.providers.base import ProviderError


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
    from math import log
    from statistics import pstdev

    rows = sorted(candles, key=lambda x: x.open_time)
    closes = [r.close for r in rows]
    result = dict(atr=None, atr_pct=None, rsi=None, rvol=None, volatility=None,
                  ichimoku=None, sparkline=closes[-40:], bars=len(rows),
                  as_of=rows[-1].close_time if rows else None)
    if not rows or any(c <= 0 for c in closes):
        return result
    changes = [b-a for a,b in zip(closes, closes[1:])]
    tr = [max(r.high-r.low, abs(r.high-prev), abs(r.low-prev))
          for r,prev in zip(rows[1:], closes)]
    def wilder(values):
        if len(values) < 14:
            return None
        value = sum(values[:14])/14
        for item in values[14:]:
            value = (value*13+item)/14
        return value
    atr = wilder(tr)
    gain = wilder([max(0,d) for d in changes])
    loss = wilder([max(0,-d) for d in changes])
    result["atr"] = atr
    result["atr_pct"] = atr/closes[-1]*100 if atr is not None else None
    if gain is not None and loss is not None:
        result["rsi"] = 50 if gain == loss == 0 else 100 if loss == 0 else 100-100/(1+gain/loss)
    if len(rows) >= 21:
        avg = sum(r.volume for r in rows[-21:-1])/20
        result["rvol"] = rows[-1].volume/avg if avg > 0 else None
        result["volatility"] = pstdev([log(b/a) for a,b in zip(closes[-21:-1],closes[-20:])])*100
    # Compare current close with cloud projected from 26 bars earlier.
    if len(rows) >= 78:
        past = rows[:-26]
        def mid(n):
            return (max(r.high for r in past[-n:])+min(r.low for r in past[-n:]))/2
        a,b = (mid(9)+mid(26))/2,mid(52)
        result["ichimoku"] = "above" if closes[-1]>max(a,b) else "below" if closes[-1]<min(a,b) else "inside"
    return result
