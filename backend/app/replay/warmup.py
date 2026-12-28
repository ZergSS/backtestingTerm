"""Bounded chart-only context, strictly before the simulated start."""
from datetime import UTC, timedelta
from zoneinfo import ZoneInfo

from app.models.market import Candle, Exchange, Timeframe
from app.providers.base import ProviderError
from app.replay.aggregator import MINUTES, ReplayBar, TimeframeAggregator, bucket_bounds

# Enough for standard Ichimoku (52 + 26), MACD, ADX and stable EMA seeds.
# Longer user-defined periods remain valid, but need enough actual exchange bars.
WARMUP_BARS = 256


def history_begin(exchange, timeframe, before, bars=WARMUP_BARS):
    start, _ = bucket_bounds(before, exchange, timeframe)
    # MOEX has weekends, evenings and holidays; allow more calendar time for
    # intraday/day candles without assuming a fixed exchange trading schedule.
    factor = 3 if exchange == Exchange.MOEX and timeframe not in (Timeframe.W1, Timeframe.MONTH) else 1
    local = start.astimezone(ZoneInfo("Europe/Moscow") if exchange == Exchange.MOEX else UTC)
    if timeframe == Timeframe.MONTH:
        year, month = divmod(local.year*12+local.month-1-bars, 12)
        return local.replace(year=year,month=month+1,day=1).astimezone(UTC)
    if timeframe == Timeframe.W1:
        return (local-timedelta(weeks=bars)).astimezone(UTC)
    seconds = 30 if timeframe == Timeframe.S30 else 86400 if timeframe == Timeframe.D1 else 60*MINUTES[timeframe]
    return start-timedelta(seconds=seconds*bars*factor)


async def recent_closed(provider, exchange, market, symbol, timeframe, before, bars=WARMUP_BARS):
    """Use native timeframe history, not months of minute data. No future OHLC."""
    end, _ = bucket_bounds(before, exchange, timeframe)
    begin = history_begin(exchange, timeframe, end, bars)
    # For 30s archives use the already bounded minute/30s Replay seed instead.
    rows = await provider.get_candles(market, symbol, timeframe, begin, end)
    # A short MOEX lookback can fall entirely on a weekend or long holiday.
    # Extend only when necessary, rather than always loading 14 days of 1m.
    if (exchange==Exchange.MOEX and timeframe in MINUTES and len(rows)<bars
            and end-begin<timedelta(days=14)):
        earlier,_=bucket_bounds(end-timedelta(days=14),exchange,timeframe)
        rows=list(await provider.get_candles(market,symbol,timeframe,earlier,begin))+list(rows)
        begin=earlier
    items = {}
    for row in rows:
        if not begin <= row.open_time < row.close_time <= end:
            raise ProviderError("Warmup provider returned out-of-range candle")
        start, finish = bucket_bounds(row.open_time, exchange, timeframe)
        if finish > end or row.close_time > finish:
            raise ProviderError("Warmup candle crosses target boundary")
        candle = row.model_copy(update={"open_time":start,"close_time":finish})
        if start in items and items[start] != candle:
            raise ProviderError("Conflicting warmup candles")
        items[start] = candle
    return tuple(items[t] for t in sorted(items))[-bars:]


async def replay_context(provider, exchange, market, symbol, timeframe, start,
                         base_rows, coverage_start, base_seconds):
    """Build the immutable pre-start chart for a selected timeframe.

    Open bucket: combine already closed native days with elapsed base candles.
    Those chart-only rows never enter the order execution history.
    """
    base_rows=tuple(base_rows)
    bucket, finish = bucket_bounds(start, exchange, timeframe)
    agg=TimeframeAggregator(exchange,timeframe,base_seconds,5000)
    for row in base_rows:
        agg.ingest(row,row.close_time)
    available=tuple(b for b in agg.snapshot(start) if b.candle.open_time>=coverage_start)
    # Existing base warmup is sufficient for fast frames; no extra API request.
    if (timeframe == Timeframe.S30 or
            (sum(b.closed for b in available)>=WARMUP_BARS and bucket>=coverage_start)):
        return available
    # A full native closed candle is safe only when its bucket ends before start.
    history = await recent_closed(provider,exchange,market,symbol,timeframe,bucket)
    context = [ReplayBar(row,row.close_time,True) for row in history]
    parts = []
    if bucket < start:
        # Week/month can start weeks before the two-day base warmup. Fetch
        # complete days to a boundary within that coverage, not 30 days of 1m.
        split = bucket
        if bucket < coverage_start:
            _, day_end = bucket_bounds(coverage_start,exchange,Timeframe.D1)
            split = min(day_end,start)
            if split > bucket:
                daily = await provider.get_candles(market,symbol,Timeframe.D1,bucket,split)
                for row in daily:
                    if not bucket<=row.open_time<row.close_time<=split:
                        raise ProviderError("Opening bucket history outside elapsed day range")
                parts.extend(daily)
        parts.extend(row for row in base_rows if split<=row.open_time and row.close_time<=start)
        if parts:
            parts.sort(key=lambda row:row.open_time)
            if any(a.close_time>b.open_time for a,b in zip(parts,parts[1:])):
                raise ProviderError("Overlapping opening bucket history")
            candle=Candle(open_time=bucket,close_time=finish,open=parts[0].open,
                          high=max(p.high for p in parts),low=min(p.low for p in parts),
                          close=parts[-1].close,volume=sum(p.volume for p in parts))
            context.append(ReplayBar(candle,parts[-1].close_time,False))
    return tuple(context)
