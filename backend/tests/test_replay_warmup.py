"""Integration of native historical context and causal base-candle Replay."""
from datetime import UTC, datetime, timedelta

import pytest
import asyncio
from functools import wraps

from app.models.market import Candle, Exchange, Timeframe
from app.providers.base import ProviderError
from app.replay.aggregator import ReplayBar, bucket_bounds
from app.replay.clock import VirtualClock
from app.replay.engine import ReplayEngine
from app.replay.warmup import WARMUP_BARS, recent_closed, replay_context
from app.technical.ichimoku import ichimoku_plot
from app.trading import AccountConfig

START = datetime(2025, 6, 18, 12, 34, tzinfo=UTC)
MIN = timedelta(minutes=1)


def sync_test(test):
    @wraps(test)
    def run(*args,**kwargs):
        return asyncio.run(test(*args,**kwargs))
    return run


class Provider:
    def __init__(self, exchange):
        self.exchange=exchange
        self.calls=[]

    async def get_candles(self, market,symbol,timeframe,start,end):
        self.calls.append((timeframe,start,end))
        rows=[]
        cursor,_=bucket_bounds(start,self.exchange,timeframe)
        while cursor<end:
            _,finish=bucket_bounds(cursor,self.exchange,timeframe)
            if start<=cursor and finish<=end:
                # A non-flat deterministic market, one unit volume per minute.
                value=100+(cursor.day%10)
                rows.append(Candle(open_time=cursor,close_time=finish,open=value,
                                   high=value+2,low=value-2,close=value+1,
                                   volume=(finish-cursor).total_seconds()/60))
            cursor=finish
        return rows


def base_rows(start=START):
    return [Candle(open_time=start+i*MIN,close_time=start+(i+1)*MIN,open=110,
                   high=112,low=109,close=111,volume=1)
            for i in range(-2*24*60,10)]


@sync_test
@pytest.mark.parametrize("exchange",list(Exchange))
@pytest.mark.parametrize("frame",[Timeframe.M5,Timeframe.M15,Timeframe.M30,Timeframe.H1,
                                   Timeframe.H4,Timeframe.D1,Timeframe.W1,Timeframe.MONTH])
async def test_context_full_cloud_and_causal_partial(exchange,frame):
    provider=Provider(exchange)
    rows=base_rows()
    engine=ReplayEngine(VirtualClock(START,START+10*MIN),exchange,Timeframe.M1,rows,snapshot_limit=5000)
    context=await replay_context(provider,exchange,"linear","TEST",frame,START,
                                 engine.prestart_rows(),START-timedelta(days=2),60)
    engine.install_chart_context(frame,context)
    engine.initialize_trading(AccountConfig())
    state=engine.set_timeframe(frame)
    closed=[bar.candle for bar in state.bars if bar.closed]
    assert len(closed)>=78
    assert all(c.close_time<=START for c in closed)
    assert all(bar.available_at<=START for bar in state.bars)
    assert all(end<=START for _,_,end in provider.calls)
    plot=ichimoku_plot(closed)
    assert all(plot[k] for k in ("tenkan","kijun","span_a","span_b","chikou"))
    assert any(p["index"]==len(closed)-1 for p in plot["span_b"])
    assert plot["span_b"][-1]["index"]==len(closed)-1+26
    # Execution tape does not include native prehistory or trade before start.
    assert len(engine._minutes)==len(rows)
    assert len(engine.equity_history)==1
    bucket,_=bucket_bounds(START,exchange,frame)
    initial_partial=state.bars[-1]
    assert initial_partial.candle.open_time==bucket and not initial_partial.closed
    advanced=engine.step()
    assert len(engine.equity_history)==2
    assert advanced.bars[-1].candle.volume==initial_partial.candle.volume+1
    if frame in (Timeframe.W1,Timeframe.MONTH):
        assert any(t==Timeframe.D1 for t,_,_ in provider.calls)
        # One unit per elapsed minute: no duplicated days or missing boundary.
        assert initial_partial.candle.volume==(START-bucket).total_seconds()/60
    # Switching back doesn't change orders or rewind execution.
    engine.set_timeframe(Timeframe.M1)
    again=engine.set_timeframe(frame)
    assert again.bars==advanced.bars
    assert len(engine.equity_history)==2


@sync_test
async def test_seed_rewind_hides_future_and_keeps_context():
    rows=base_rows()
    engine=ReplayEngine(VirtualClock(START,START+10*MIN),Exchange.BYBIT,Timeframe.D1,rows)
    provider=Provider(Exchange.BYBIT)
    context=await replay_context(provider,Exchange.BYBIT,"linear","TEST",Timeframe.D1,START,
                                 engine.prestart_rows(),START-timedelta(days=2),60)
    engine.install_chart_context(Timeframe.D1,context)
    first=engine.snapshot()
    later=engine.seek(START+10*MIN)
    assert later.bars[-1].candle.volume==first.bars[-1].candle.volume+10
    assert engine.seek(START).bars==first.bars
    future=rows[-1]
    with pytest.raises(ValueError):
        engine.install_chart_context(Timeframe.M1,(ReplayBar(future,future.close_time,True),))


@sync_test
async def test_recent_closed_rejects_future_and_normalizes_moex_wall_clock():
    provider=Provider(Exchange.MOEX)
    rows=await recent_closed(provider,Exchange.MOEX,"shares","SBER",Timeframe.MONTH,START)
    assert len(rows)==WARMUP_BARS
    from zoneinfo import ZoneInfo
    msk=ZoneInfo("Europe/Moscow")
    assert all(c.open_time.astimezone(msk).day==1 and c.open_time.astimezone(msk).hour==0
               and c.close_time.astimezone(msk).day==1 and c.close_time.astimezone(msk).hour==0 for c in rows)
    assert rows[-1].close_time<=START
    async def future(*args):
        return [base_rows()[-1]]
    provider.get_candles=future
    with pytest.raises(ProviderError,match="out-of-range"):
        await recent_closed(provider,Exchange.MOEX,"shares","SBER",Timeframe.MONTH,START)


@sync_test
async def test_moex_short_history_extends_across_holidays():
    provider=Provider(Exchange.MOEX)
    original=provider.get_candles
    async def holiday(market,symbol,timeframe,begin,end):
        rows=await original(market,symbol,timeframe,begin,end)
        # Simulate several days without trading before the cutoff.
        return [row for row in rows if row.close_time<=START-timedelta(days=3)]
    provider.get_candles=holiday
    rows=await recent_closed(provider,Exchange.MOEX,"shares","SBER",Timeframe.M1,START)
    assert len(rows)==WARMUP_BARS
    assert len(provider.calls)==2
    assert all(row.close_time<=START-timedelta(days=3) for row in rows)
