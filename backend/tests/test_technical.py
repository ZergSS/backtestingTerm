from datetime import UTC, datetime, timedelta
from math import fsum
from types import SimpleNamespace
from unittest import TestCase
import random

from app.models.market import Candle
from app.screener import technical_metrics
from app.technical import ATR, EMA, RMA, RSI, SMA, WMA, atr, ema, rma, rsi, sma, wma

START = datetime(2024, 1, 1, tzinfo=UTC)
MINUTE = timedelta(minutes=1)


def bar(i, close, high=None, low=None):
    return Candle(open_time=START+i*MINUTE, close_time=START+(i+1)*MINUTE,
                  open=close, close=close, high=close+1 if high is None else high,
                  low=close-1 if low is None else low, volume=i+1)


class TechnicalTests(TestCase):
    def assertSeries(self, actual, expected):
        self.assertEqual(len(actual), len(expected))
        for a,b in zip(actual, expected):
            if b is None:
                self.assertIsNone(a)
            else:
                self.assertAlmostEqual(a,b,places=10)

    def test_moving_average_known_values(self):
        data = [1,2,3,4,8]
        self.assertSeries(sma(data,3),[None,None,2,3,5])
        self.assertSeries(ema(data,3),[None,None,2,3,5.5])
        self.assertSeries(wma(data,3),[None,None,14/6,20/6,35/6])
        self.assertSeries(rma(data,3),[None,None,2,8/3,40/9])

    def test_stream_and_batch_match_exactly(self):
        data = [100 + (i*13)%17/10 for i in range(2500)]
        for model, batch in ((SMA,sma),(EMA,ema),(WMA,wma),(RMA,rma),(RSI,rsi)):
            with self.subTest(model=model.__name__):
                indicator=model(14)
                self.assertEqual([indicator.update(v) for v in data], batch(data,14))
                self.assertEqual(batch(data,14)[:150], batch(data[:150],14))
        rows=[bar(i,p) for i,p in enumerate(data)]
        state=ATR(14)
        self.assertEqual([state.update(b.high,b.low,b.close) for b in rows],atr(rows,14))
        self.assertEqual(atr(rows,14)[:150],atr(rows[:150],14))

    def test_future_outliers_cannot_change_existing_prefix(self):
        prices=[100,101,103,99,104,101]
        for batch in (sma,ema,wma,rma,rsi):
            with self.subTest(batch=batch.__name__):
                prefix=batch(prices,3)
                self.assertEqual(prefix,batch(prices+[1,10000000],3)[:len(prefix)])
        rows=[bar(i,p) for i,p in enumerate(prices)]
        self.assertEqual(atr(rows,3),atr(rows+[bar(len(rows),999999)],3)[:len(rows)])

    def test_empty_short_and_period_one(self):
        data=[4,5,3]
        for batch in (sma,ema,wma,rma,rsi):
            self.assertEqual(batch([],4),[])
            self.assertEqual(batch(data,4),[None,None,None])
        for batch in (sma,ema,wma,rma):
            self.assertEqual(batch(data,1),data)
        self.assertEqual(rsi(data,1),[None,100,0])
        self.assertEqual(atr([],1),[])
        self.assertEqual(atr([bar(0,100)],1),[None])
        self.assertEqual(atr([bar(0,100),bar(1,105)],1),[None,6])

    def test_rsi_known_and_flat_prices(self):
        self.assertSeries(rsi([1,2,3,2,2,4],2),[None,None,100,50,50,90])
        self.assertEqual(rsi([10]*5,2),[None,None,50,50,50])
        self.assertEqual(rsi([1,2,3,4],2),[None,None,100,100])
        self.assertEqual(rsi([4,3,2,1],2),[None,None,0,0])

    def test_atr_true_range_and_gap(self):
        rows=[SimpleNamespace(high=h,low=l,close=c) for h,l,c in (
            (12,9,10),(13,11,12),(12,8,9),(11,10,10))]
        self.assertSeries(atr(rows,2),[None,None,3.5,2.75])
        # Gaps do not generate synthetic observations; use last observed close.
        rows=[bar(0,100),bar(100,110),bar(101,108)]
        self.assertSeries(atr(rows,2),[None,None,7])

    def test_bad_periods_and_nonfinite_data(self):
        for model in (SMA,EMA,WMA,RMA,RSI,ATR):
            for period in (0,-1,2.5,True):
                with self.subTest(model=model.__name__,period=period),self.assertRaises(ValueError):
                    model(period)
        for model in (SMA,EMA,WMA,RMA,RSI):
            for bad in (float("nan"),float("inf"),float("-inf"),None):
                state=model(2)
                state.update(10)
                with self.assertRaises(ValueError):
                    state.update(bad)
                reference=model(2)
                reference.update(10)
                self.assertEqual(state.update(20),reference.update(20))
        state=ATR(2)
        state.update(11,9,10)
        for args in ((1,2,1.5),(11,9,12),(float("nan"),9,10)):
            with self.assertRaises(ValueError):
                state.update(*args)
        self.assertIsNone(state.update(13,11,12))
        self.assertAlmostEqual(state.update(12,8,9),3.5)

    def test_rebase_limits_rolling_roundoff(self):
        rng=random.Random(11)
        data=[1e6+rng.random()*10 for _ in range(12000)]
        period=37
        simple,weighted=sma(data,period),wma(data,period)
        for i in range(period-1,len(data),137):
            window=data[i-period+1:i+1]
            self.assertAlmostEqual(simple[i],fsum(window)/period,places=6)
            self.assertAlmostEqual(weighted[i],fsum(j*v for j,v in enumerate(window,1))/(period*(period+1)/2),places=6)
        self.assertEqual(sma([1e16,1,1],2)[-1],1)
        self.assertEqual(wma([1e16,1,1],2)[-1],1)

    def test_screener_keeps_previous_wilder_convention(self):
        rows=[bar(i,100+(i*7)%13) for i in range(80)]
        closes=[b.close for b in rows]
        changes=[b-a for a,b in zip(closes,closes[1:])]
        ranges=[max(b.high-b.low,abs(b.high-a),abs(b.low-a)) for b,a in zip(rows[1:],closes)]

        def old_wilder(values):
            value=sum(values[:14])/14
            for x in values[14:]:
                value=(value*13+x)/14
            return value

        expected_atr=old_wilder(ranges)
        gain=old_wilder([max(0,d) for d in changes])
        loss=old_wilder([max(0,-d) for d in changes])
        metrics=technical_metrics(list(reversed(rows)))
        self.assertAlmostEqual(metrics["atr"],expected_atr)
        self.assertAlmostEqual(metrics["rsi"],100-100/(1+gain/loss))
        self.assertAlmostEqual(metrics["atr_pct"],expected_atr/closes[-1]*100)
        self.assertEqual(metrics["bars"],80)
        self.assertEqual(metrics["as_of"],rows[-1].close_time)
        self.assertIsNone(technical_metrics(rows[:14])["atr"])
        self.assertIsNone(technical_metrics(rows[:14])["rsi"])
        self.assertIsNotNone(technical_metrics(rows[:15])["atr"])
        self.assertIsNotNone(technical_metrics(rows[:15])["rsi"])
