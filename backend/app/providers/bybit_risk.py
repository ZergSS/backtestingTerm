from datetime import UTC, datetime, timedelta
from decimal import Decimal

from app.providers.base import ProviderError


async def historical_risk(provider, symbol, start, end):
    """Fetch complete minute marks and funding events for an interval."""
    lower = int(start.timestamp()*1000)
    upper = int(end.timestamp()*1000)
    marks = {}
    cursor = upper-1
    while cursor >= lower:
        result = await provider._get("/v5/market/mark-price-kline", {
            "category":"linear", "symbol":symbol, "interval":"1",
            "start":lower, "end":cursor, "limit":1000,
        })
        rows = result["list"]
        if not rows:
            break
        for row in rows:
            t = int(row[0])
            if lower <= t and t+60000 <= upper:
                prices = tuple(Decimal(str(x)) for x in row[1:5])
                if any(not x.is_finite() or x <= 0 for x in prices):
                    raise ProviderError("Invalid mark price")
                marks[datetime.fromtimestamp((t+60000)/1000, UTC)] = prices
        oldest = min(int(r[0]) for r in rows)
        if oldest > cursor:
            raise ProviderError("Mark pagination did not advance")
        cursor = oldest-1
    funding = {}
    cursor = upper
    while cursor > lower:
        result = await provider._get("/v5/market/funding/history", {
            "category":"linear", "symbol":symbol, "startTime":lower,
            "endTime":cursor, "limit":200,
        })
        rows = result["list"]
        if not rows:
            break
        for row in rows:
            t = int(row["fundingRateTimestamp"])
            if lower < t <= upper:
                rate = Decimal(row["fundingRate"])
                if not rate.is_finite():
                    raise ProviderError("Invalid historical funding")
                funding[datetime.fromtimestamp(t/1000, UTC)] = rate
        oldest = min(int(r["fundingRateTimestamp"]) for r in rows)
        if oldest > cursor:
            raise ProviderError("Funding pagination did not advance")
        cursor = oldest-1
    return marks, funding


def validate_marks(marks, start, end):
    cursor = start.replace(second=0, microsecond=0)+timedelta(minutes=1)
    while cursor <= end:
        if cursor not in marks:
            raise ProviderError(f"Missing historical Mark Price at {cursor.isoformat()}")
        cursor += timedelta(minutes=1)
