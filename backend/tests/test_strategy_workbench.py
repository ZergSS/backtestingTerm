from datetime import UTC,datetime,timedelta
from decimal import Decimal as D
from math import sin
from pathlib import Path
from unittest import TestCase

from pydantic import ValidationError

from app.backtest.data import BacktestInput,HistoricalDataset,InstrumentKey,StrategySpec
from app.backtest.reporting import build_report
from app.models.market import Candle,Timeframe
from app.strategies.sdk import SignalStrategy,Submit,OrderRequest,run_strategy
from app.strategies.visual import VisualStrategyDefinition,run_visual
from app.trading import AccountConfig
from strategy_examples.ema_cross import EMACross

START=datetime(2025,12,1,tzinfo=UTC)
MIN=timedelta(minutes=1)


def bar(i,value):
    return Candle(open_time=START+i*MIN,close_time=START+(i+1)*MIN,open=value,
                  high=value+1,low=value-1,close=value,volume=10)


def inputs(rows,*,start=START,market="linear",symbol="BTCUSDT",exchange="bybit",config=None):
    data=HistoricalDataset.from_history(instrument=InstrumentKey(exchange=exchange,market=market,symbol=symbol),
        warmup_start=rows[0].open_time,start=start,end=rows[-1].close_time,candles=rows)
    return BacktestInput.from_config(data,config or AccountConfig())


def operands(left="close",value=100,op="gt"):
    return {"match":"all","conditions":[{"left":{"kind":"price","field":left},
            "operator":op,"right":{"kind":"constant","value":value}}]}


def definition(**changes):
    return VisualStrategyDefinition.model_validate({"name":"test","signal_timeframe":"1m",
        "long_entry":operands(),"risk":{"margin":"10"},**changes})


class StrategySDKTests(TestCase):
    def test_closed_higher_frame_signal_and_next_base_execution(self):
        seen=[]
        class First(SignalStrategy):
            def on_signal(self,c):
                seen.append((c.index,c.candle.close_time,c.time,c.account.index))
                if c.index==0:
                    return [Submit(request=OrderRequest(side="long",margin=D(10)))]
        rows=[bar(i,100+i) for i in range(12)]
        result=run_strategy(inputs(rows),First,signal_timeframe="5m")
        self.assertEqual(seen,[(0,START+5*MIN,START+5*MIN,4),(1,START+10*MIN,START+10*MIN,9)])
        self.assertEqual(result.orders[0]["created_at"],START+5*MIN)
        self.assertEqual(result.final_state["positions"][0]["entry"],D(105))
        self.assertEqual(result.effective_signal_timeframe,Timeframe.M5)
        self.assertEqual(build_report(result).metadata["signal_timeframe"],"5m")

    def test_warmup_no_command_and_partial_bucket_not_delivered(self):
        warmed,seen=[],[]
        class Recorder(SignalStrategy):
            def on_signal_warmup(self,b):
                warmed.append(b.candle.close_time)
            def on_signal(self,c):
                seen.append(c.candle.close_time)
        rows=[bar(i,100+i) for i in range(-10,8)]
        run_strategy(inputs(rows),Recorder,signal_timeframe="5m")
        self.assertEqual(warmed,[START-5*MIN,START])
        self.assertEqual(seen,[START+5*MIN])
        class Invalid(SignalStrategy):
            def on_signal_warmup(self,b):
                return [Submit(request=OrderRequest(side="long",margin=D(10)))]
        with self.assertRaisesRegex(ValueError,"warmup"):
            run_strategy(inputs(rows),Invalid,signal_timeframe="5m")

    def test_pre_start_bucket_delayed_by_gap_cannot_trade(self):
        warm,trade=[],[]
        class Recorder(SignalStrategy):
            def on_signal_warmup(self,b): warm.append(b.candle.close_time)
            def on_signal(self,c): trade.append(c.candle.close_time)
        rows=[bar(i,100) for i in (-4,-3,6,9,10,14)]
        run_strategy(inputs(rows),Recorder,signal_timeframe="5m")
        self.assertEqual(warm,[START])
        self.assertEqual(trade,[START+10*MIN,START+15*MIN])

    def test_coverage_policy_and_timeframe_affect_identity(self):
        rows=[bar(i,100) for i in (0,1,5,6,7,8,9)]
        spec=StrategySpec.from_parameters("same","1",{})
        class Empty(SignalStrategy): pass
        frozen=inputs(rows)
        permissive=run_strategy(frozen,Empty,signal_timeframe="5m",strategy_spec=spec)
        strict=run_strategy(frozen,Empty,signal_timeframe="5m",require_full_coverage=True,strategy_spec=spec)
        minute=run_strategy(frozen,Empty,signal_timeframe="1m",strategy_spec=spec)
        self.assertEqual(len({permissive.run_id,strict.run_id,minute.run_id}),3)
        self.assertEqual(permissive.input_id,strict.input_id)

    def test_strict_coverage_skips_incomplete_bucket(self):
        seen=[]
        class Records(SignalStrategy):
            def on_signal(self,c): seen.append(c.bar.observed_bars)
        rows=[bar(i,100) for i in (0,1,5,6,7,8,9)]
        run_strategy(inputs(rows),Records,signal_timeframe="5m",require_full_coverage=True)
        self.assertEqual(seen,[5])


class VisualTests(TestCase):
    def test_visual_and_python_same_orders_trades_equity(self):
        rows=[bar(i,100+8*sin(i/15)) for i in range(-120,900)]
        frozen=inputs(rows)
        visual=VisualStrategyDefinition.model_validate_json(
            Path(__file__).resolve().parents[1].joinpath("strategy_examples/ema_cross.json").read_text())
        a=run_visual(frozen,visual)
        b=run_strategy(frozen,EMACross,signal_timeframe="5m")
        self.assertTrue(a.trades)
        self.assertEqual(a.orders,b.orders)
        self.assertEqual(a.trades,b.trades)
        self.assertEqual(a.equity_history,b.equity_history)
        self.assertEqual(a.command_log,b.command_log)
        self.assertEqual(a,run_visual(frozen,visual))

    def test_entry_exit_and_no_duplicate_orders(self):
        rows=[bar(i,p) for i,p in enumerate([99,101,103,105,98,97,96])]
        cfg=definition(long_entry=operands(op="cross_above"),long_exit=operands(op="cross_below"))
        result=run_visual(inputs(rows),cfg)
        self.assertEqual(len(result.orders),1)
        self.assertEqual(len(result.trades),1)
        self.assertEqual(result.trades[0]["entry"],D(103))
        self.assertEqual(result.trades[0]["exit"],D(97))

    def test_opposed_entries_are_skipped_and_short_only_works(self):
        rows=[bar(i,p) for i,p in enumerate([101,102,103,104])]
        conflict=run_visual(inputs(rows),definition(short_entry=operands()))
        self.assertEqual(conflict.orders,())
        only_short=run_visual(inputs(rows),definition(long_entry=None,short_entry=operands()))
        self.assertEqual(len(only_short.orders),1)
        self.assertEqual(only_short.final_state["positions"][0]["side"],"short")

    def test_warmup_null_no_entry_until_both_cross_values_known(self):
        rows=[bar(i,p) for i,p in enumerate([99,99,101,105,99,95,101,105,106])]
        cfg=definition(indicators=[{"id":"avg","kind":"sma","period":3}],
            long_entry={"conditions":[{"left":{"kind":"price","field":"close"},"operator":"cross_above",
                                      "right":{"kind":"indicator","indicator_id":"avg"}}]})
        result=run_visual(inputs(rows),cfg)
        self.assertEqual(len(result.orders),1)
        self.assertEqual(result.orders[0]["created_at"],START+7*MIN)

    def test_protection_levels_and_spot_short_rejected(self):
        rows=[bar(i,p) for i,p in enumerate([101,102,103,104])]
        result=run_visual(inputs(rows),definition(risk={"margin":"10","stop_loss_pct":"1","take_profit_pct":"2"}))
        order=result.orders[0]["request"]
        self.assertEqual(order["sl_mode"],"price_pct")
        self.assertEqual(order["tp_mode"],"price_pct")
        self.assertEqual(order["stop_loss"],D(1))
        spot=inputs(rows,market="spot")
        with self.assertRaisesRegex(ValueError,"Spot"):
            run_visual(spot,definition(long_entry=None,short_entry=operands()))

    def test_validation_duplicate_missing_reference_and_invalid_rules(self):
        for changes in ({"long_entry":None},
                        {"long_exit":operands(),"long_entry":None,"short_entry":operands()},
                        {"indicators":[{"id":"a","kind":"sma"},{"id":"a","kind":"ema"}]},
                        {"long_entry":{"conditions":[{"left":{"kind":"indicator","indicator_id":"missing"},
                                                     "operator":"gt","right":{"kind":"constant","value":0}}]}},
                        {"long_entry":{"conditions":[{"left":{"kind":"price","field":"close"},
                                                     "operator":"gt","right":{"kind":"constant","value":float("inf")}}]}},
                        {"short_entry":operands(),"risk":{"margin":"10","take_profit_pct":100}}):
            with self.subTest(changes=changes),self.assertRaises(ValidationError):
                definition(**changes)
