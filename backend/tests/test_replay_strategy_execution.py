"""11.1: trusted incremental execution, identical to offline Core."""
from decimal import Decimal as D, localcontext
from dataclasses import asdict
from types import SimpleNamespace
from datetime import timedelta

import pytest

from app.backtest.runner import Strategy, StrategyExecution, Submit, run_backtest
from app.models.market import Exchange, Timeframe
from app.replay.clock import ClockState, VirtualClock
from app.replay.engine import ReplayEngine
from app.replay.aggregator import ReplayBar
from app.strategies.sdk import SignalStrategy, StrategyEnvironment, run_strategy
from app.trading import AccountConfig, OrderRequest
from test_backtest_runner import START, MIN, RoundTrip, bar, inputs


def attach(frozen, factory, *, rows=None, clock_source=lambda: 0.0, snapshot_limit=2, timeframe=Timeframe.M1):
    dataset=frozen.dataset
    replay=ReplayEngine(VirtualClock(dataset.start,dataset.end,60,clock_source),
                        dataset.instrument.exchange,timeframe,
                        dataset.candles if rows is None else rows,
                        dataset.instrument.base_seconds,snapshot_limit=snapshot_limit)
    replay.stream_spec=SimpleNamespace(market=dataset.instrument.market,symbol=dataset.instrument.symbol)
    replay.initialize_strategy(dataset.instrument,frozen.account_config(),factory,
                               warmup_start=dataset.warmup_start)
    return replay


def assert_parity(run,replay):
    execution=replay.strategy_execution
    assert execution.processed_bars==run.processed_bars
    assert execution.warmup_bars==run.warmup_bars
    assert execution.observed_through==run.observed_through
    assert tuple(replay.equity_history)==run.equity_history
    assert tuple(execution.command_log)==run.command_log
    assert tuple(dict(t) for t in replay.trading.trades)==run.trades
    assert tuple({**asdict(o),"request":o.request.model_dump()} for o in replay.trading.orders)==run.orders
    assert replay.trading.snapshot()==run.final_state


@pytest.mark.parametrize("market,exchange,symbol,price,amount,leverage,config",[
    ("linear","bybit","BTCUSDT",100,"100",3,{}),
    ("linear","bybit","BTCUSDT",100,"100",3,{"margin_mode":"cross"}),
    ("spot","bybit","BTCUSDT",100,"100",1,{}),
    ("inverse","bybit","BTCUSD",100000,".001",2,{"balance":D(".01"),"quantity_step":D(1),"min_quantity":D(1)}),
    ("shares","moex","SBER",100,"1000",2,{"balance":D(10000),"max_leverage":5,"quantity_step":D(10),"min_quantity":D(10)}),
    ("futures","moex","RIH4",100000,"2",1,{"balance":D(100000),"contract_margin":D(15000),"tick_value":D(20),
         "price_step":D(10),"quantity_step":D(1),"min_quantity":D(1)}),
])
def test_automatic_replay_exact_offline_parity(market,exchange,symbol,price,amount,leverage,config):
    rows=[bar(0,price),bar(1,price),bar(2,price),bar(5,price+10)]
    frozen=inputs(rows,market=market,exchange=exchange,symbol=symbol,
                  config=AccountConfig(fee_rate=D(".001"),**config),end=START+8*MIN)
    factory=lambda:RoundTrip("long" if market=="spot" else "short",amount,leverage)
    expected=run_backtest(frozen,factory)
    replay=attach(frozen,factory)
    # A seek or chart reset must not replay orders/trades twice.
    replay.step()
    assert replay.trading.orders[0].status=="pending"
    replay.set_timeframe(Timeframe.M5)
    replay.snapshot()
    replay.seek(START+3*MIN)
    assert replay.trading.positions
    replay.seek(START+5*MIN)  # gap, no synthetic event
    assert replay.strategy_execution.processed_bars==2
    replay.seek(replay.clock.end)
    replay.set_timeframe(Timeframe.D1)
    replay.snapshot()
    assert_parity(expected,replay)


def test_partial_clock_buffer_gap_fast_play_and_chart_context():
    rows=[bar(i,100+i) for i in [0,1,2,10,11,12]]
    frozen=inputs(rows,end=START+14*MIN)
    seen=[]
    class Recorder(Strategy):
        def on_warmup(self,candle): seen.append(("warm",candle.close_time))
        def on_bar(self,ctx): seen.append(("trade",ctx.time))
    now=[0.0]
    replay=attach(frozen,Recorder,rows=rows[:3],clock_source=lambda:now[0])
    replay.initialize_buffer(START+3*MIN)
    # Chart-only historical data must never become strategy warmup.
    chart=Candle_for_chart()
    replay.install_chart_context(Timeframe.H1,(chart,))
    replay.set_timeframe(Timeframe.H1)
    assert seen==[("warm",START+MIN)]
    replay.play()
    now[0]=.5
    assert replay.snapshot().strategy_processed_bars==0
    now[0]=99
    stalled=replay.snapshot()
    assert stalled.buffer_stalled and stalled.strategy_processed_bars==2
    replay.append_history(rows[3:],replay.clock.end)
    assert replay.snapshot().strategy_processed_bars==2
    replay.set_skip_gaps(True)
    # Gap jump may expose time, but no signal before the next candle CLOSE.
    assert replay.snapshot().strategy_processed_bars==2
    now[0]+=100
    assert replay.snapshot().clock.state==ClockState.FINISHED
    assert [t for mode,t in seen if mode=="trade"]==[c.close_time for c in rows[1:]]
    assert_parity(run_backtest(frozen,Strategy),replay)


def Candle_for_chart():
    from app.models.market import Candle
    # Partial pre-start H1 context, as available at the session's start.
    candle=Candle(open_time=START,close_time=START+timedelta(hours=1),
                  open=1,high=1,low=1,close=1,volume=1)
    return ReplayBar(candle,START+MIN,False)


def test_sdk_higher_signal_timeframe_independent_of_chart_and_economic_parity():
    rows=[bar(i,100+i) for i in range(23)]
    frozen=inputs(rows,start=START+5*MIN)
    env=StrategyEnvironment(frozen.dataset.instrument,Timeframe.M5,frozen.dataset.start)
    seen=[]
    class Signals(SignalStrategy):
        def on_signal(self,c):
            seen.append(c.time)
            if not c.account.positions and not c.account.pending_orders:
                return [Submit(request=OrderRequest(side="long",margin=D(100)))]
    expected=run_strategy(frozen,Signals,signal_timeframe=Timeframe.M5)
    offline_seen=seen[:];seen.clear()
    replay=attach(frozen,lambda:Signals(env),timeframe=Timeframe.M1)
    with localcontext() as ctx:
        ctx.prec=6
        replay.seek(START+9*MIN)
        assert not seen
        replay.set_timeframe(Timeframe.H4)
        replay.seek(START+10*MIN)
        assert seen==[START+10*MIN]
        replay.set_timeframe(Timeframe.M1)
        replay.seek(replay.clock.end)
    assert seen==offline_seen
    assert_parity(expected,replay)


def test_no_duplicate_or_unordered_base_candles_and_no_warmup_trading():
    frozen=inputs([bar(i) for i in range(4)])
    d=frozen.dataset
    execution=StrategyExecution(d.instrument,frozen.account_config(),d.start,d.warmup_candles(),RoundTrip)
    execution.advance(bar(1))
    with pytest.raises(ValueError,match="already processed"):
        execution.advance(bar(1))
    assert execution.processed_bars==1 and len(execution.account.orders)==1
    class Invalid(Strategy):
        def on_warmup(self,c): return []
    replay=ReplayEngine(VirtualClock(d.start,d.end),d.instrument.exchange,Timeframe.M1,d.candles)
    with pytest.raises(ValueError,match="Warmup"):
        replay.initialize_strategy(d.instrument,frozen.account_config(),Invalid)
    assert replay.trading is None and replay.strategy_execution is None
    with pytest.raises(ValueError,match="warmup"):
        StrategyExecution(d.instrument,frozen.account_config(),d.start,[bar(1)],Strategy)


def test_strategy_failure_freezes_without_duplicate_and_reset_restores_manual_mode():
    rows=[bar(i) for i in range(6)]
    frozen=inputs(rows)
    calls=[]
    class Broken(Strategy):
        def on_bar(self,c):
            calls.append(c.time)
            if c.index==1: raise RuntimeError("fixture fails")
    replay=attach(frozen,Broken)
    snapshot=replay.seek(replay.clock.end)
    assert snapshot.strategy_error and snapshot.clock.state==ClockState.PAUSED
    assert snapshot.clock.current==rows[2].close_time
    assert snapshot.strategy_processed_bars==1
    assert replay.strategy_execution.failed
    assert replay.snapshot()==snapshot
    for action in (replay.play,replay.step,replay.step_bar,lambda:replay.seek(replay.clock.end)):
        with pytest.raises(ValueError,match="reset"):
            action()
    assert calls==[rows[1].close_time,rows[2].close_time]
    replay.reset_trading()
    assert not replay.snapshot().strategy_active
    assert not replay.snapshot().strategy_error
    replay.stop()
    replay.initialize_trading(frozen.account_config())
    assert replay.trading is not None
    replay.seek(replay.clock.end)
    assert len(replay.equity_history)==1+len(rows[1:])


def test_attachment_guards_and_manual_mutation_guard():
    from app.main import manual_account
    from fastapi import HTTPException
    frozen=inputs([bar(i) for i in range(4)])
    replay=attach(frozen,RoundTrip)
    with pytest.raises(HTTPException) as exc:
        manual_account(replay)
    assert exc.value.status_code==409
    with pytest.raises(ValueError,match="Reset"):
        replay.initialize_trading(frozen.account_config())
    with pytest.raises(ValueError,match="Reset"):
        replay.stop()
    replay.step()
    with pytest.raises(ValueError,match="Backward"):
        replay.seek(replay.clock.start)
    replay.reset_trading()
    with pytest.raises(ValueError,match="before starting"):
        replay.initialize_strategy(frozen.dataset.instrument,frozen.account_config(),RoundTrip)
    replay.stop()
    wrong=frozen.dataset.instrument.model_copy(update={"symbol":"ETHUSDT"})
    with pytest.raises(ValueError,match="instrument"):
        replay.initialize_strategy(wrong,frozen.account_config(),RoundTrip)
    replay.initialize_trading(frozen.account_config())
    assert manual_account(replay) is replay.trading


def test_30s_strategy_replay():
    rows=[bar(i,100+i,step=MIN/2) for i in range(6)]
    frozen=inputs(rows,timeframe="30s",start=START+MIN/2)
    replay=attach(frozen,RoundTrip,timeframe=Timeframe.S30)
    replay.seek(replay.clock.end)
    assert_parity(run_backtest(frozen,RoundTrip),replay)


def test_remote_playback_clock_caps_backlog_and_preserves_pause():
    from types import SimpleNamespace
    from app.replay.clock import ClockState, VirtualClock
    from app.models.market import Exchange, Timeframe
    from app.replay.engine import ReplayEngine
    from app.trading import AccountConfig
    from app.backtest.data import InstrumentKey
    from app.strategies.sdk import SignalStrategy, StrategyEnvironment
    from test_backtest_runner import START, MIN, bar

    now = [0.]
    end = START + 300 * MIN
    clock = VirtualClock(START, end, speed=3600, source=lambda: now[0])
    engine = ReplayEngine(clock, Exchange.BYBIT, Timeframe.M1, [bar(i,100) for i in range(300)])
    instrument = InstrumentKey(exchange="bybit", market="linear", symbol="BTCUSDT")
    env = StrategyEnvironment(instrument, Timeframe.M1, START)
    class Noop(SignalStrategy):
        def on_signal(self, context):
            return None
    engine.initialize_strategy(instrument, AccountConfig(), lambda: Noop(env))
    events = []
    engine.remote_runtime = SimpleNamespace(check=lambda:None, finish=lambda:events.append("finish"),
                                            abort=lambda:events.append("abort"))
    engine.play()
    now[0] += 100
    state = engine.snapshot()
    assert state.clock.state == ClockState.PLAYING
    assert state.strategy_processed_bars == 120
    assert state.clock.current == START+120*MIN
    now[0] += 100
    state = engine.pause()
    assert state.clock.state == ClockState.PAUSED
    assert state.strategy_processed_bars == 240
    assert state.clock.current == START+240*MIN
    assert not events
    state = engine.seek(end)
    assert state.clock.state == ClockState.FINISHED
    assert state.strategy_processed_bars == 300
    assert events == ["finish"]
