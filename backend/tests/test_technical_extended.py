from datetime import UTC, datetime, timedelta
from math import log, sqrt
from statistics import fmean, pstdev
from unittest import TestCase
import random

from app.models.market import Candle
from app.screener import technical_metrics
from app.technical import (
    ADX, DMI, MACD, BollingerBands, LogVolatility, RVOL, VWAP, Volume,
    adx, bollinger, dmi, log_volatility, macd, rvol, volume, vwap,
)

START = datetime(2024, 1, 1, tzinfo=UTC)
MINUTE = timedelta(minutes=1)


def bar(i, close, high=None, low=None, volume=None):
    return Candle(open_time=START+i*MINUTE, close_time=START+(i+1)*MINUTE,
                  open=close, close=close, high=close+1 if high is None else high,
                  low=close-1 if low is None else low, volume=i+1 if volume is None else volume)


class ExtendedTechnicalTests(TestCase):
    def test_macd_sma_seed_and_independent_signal_warmup(self):
        points=macd([1,2,3,4,8],2,3,2)
        self.assertEqual([p.macd for p in points],[None,None,.5,.5,1.0])
        self.assertEqual([p.signal for p in points[:4]],[None,None,None,.5])
        self.assertAlmostEqual(points[-1].signal,5/6)
        self.assertAlmostEqual(points[-1].histogram,1/6)
        for point in macd([2]*40):
            if point.histogram is not None:
                self.assertEqual(point.histogram,0)
        self.assertEqual(macd([1,2],1,2,1)[-1].histogram,0)

    def test_dmi_known_mixed_direction_and_adx_seed(self):
        rows=[bar(i,c,h,l) for i,(h,l,c) in enumerate(
            [(10,8,9),(12,9,11),(11,7,8),(13,6,12)])]
        points=dmi(rows,2,2)
        self.assertIsNone(points[1].plus_di)
        self.assertAlmostEqual(points[2].plus_di,100/3.5)
        self.assertAlmostEqual(points[2].minus_di,100/3.5)
        self.assertEqual(points[2].dx,0)
        self.assertIsNone(points[2].adx)
        self.assertAlmostEqual(points[3].plus_di,150/5.25)
        self.assertAlmostEqual(points[3].minus_di,50/5.25)
        self.assertAlmostEqual(points[3].dx,50)
        self.assertAlmostEqual(points[3].adx,25)
        self.assertEqual(adx(rows,2,2),points)
        self.assertIs(ADX,DMI)

    def test_dmi_flat_ties_and_downtrend(self):
        flat=[bar(i,100,100,100) for i in range(5)]
        p=dmi(flat,2)[-1]
        self.assertEqual((p.plus_di,p.minus_di,p.dx,p.adx),(0,0,0,0))
        ties=[bar(0,100,101,99),bar(1,100,102,98)]
        p=dmi(ties,1,1)[-1]
        self.assertEqual((p.plus_di,p.minus_di,p.dx,p.adx),(0,0,0,0))
        p=dmi([bar(i,100-i) for i in range(6)],2)[-1]
        self.assertEqual(p.plus_di,0)
        self.assertEqual(p.minus_di,50)
        self.assertEqual(p.adx,100)

    def test_bollinger_population_stddev(self):
        points=bollinger([1,2,3,4],3,2)
        self.assertIsNone(points[1].basis)
        self.assertAlmostEqual(points[2].basis,2)
        self.assertAlmostEqual(points[2].stddev,sqrt(2/3))
        self.assertAlmostEqual(points[2].upper,2+2*sqrt(2/3))
        self.assertAlmostEqual(points[2].lower,2-2*sqrt(2/3))
        for point in bollinger([100]*4,2)[1:]:
            self.assertEqual((point.basis,point.upper,point.lower,point.stddev),(100,100,100,0))
        self.assertEqual(bollinger([7],1)[0].stddev,0)
        self.assertEqual(bollinger([1,2,3],2,0)[-1].upper,2.5)

    def test_rolling_dispersion_numerically_stable(self):
        rng=random.Random(22)
        prices=[1e12+rng.randrange(-100,101)/100 for _ in range(12000)]
        period=37
        points=bollinger(prices,period)
        for i in range(period-1,len(prices),129):
            window=prices[i-period+1:i+1]
            self.assertAlmostEqual(points[i].basis,fmean(window),places=3)
            self.assertAlmostEqual(points[i].stddev,pstdev(window),places=7)
        p=bollinger([1,1,1e16,1,2],2)[-1]
        self.assertEqual(p.basis,1.5)
        self.assertEqual(p.stddev,.5)

    def test_log_volatility_percent_unannualized(self):
        prices=[100,110,99,108,105]
        points=log_volatility(prices,3)
        self.assertEqual(points[:3],[None,None,None])
        self.assertAlmostEqual(points[3],pstdev([log(b/a) for a,b in zip(prices[:3],prices[1:4])])*100)
        self.assertAlmostEqual(points[4],pstdev([log(b/a) for a,b in zip(prices[1:4],prices[2:])])*100)
        self.assertEqual(log_volatility([100]*5,2),[None,None,0,0,0])
        self.assertEqual(log_volatility([100,110],1),[None,0])

    def test_volume_and_relative_volume_excludes_current(self):
        self.assertEqual(volume([0,5,10]),[0,5,10])
        self.assertEqual(rvol([1,2,3,4],2),[None,None,2,1.6])
        self.assertEqual(rvol([0,0,4,0,2],2),[None,None,None,0,1])
        self.assertEqual(rvol([10,0,4],1),[None,0,None])

    def test_vwap_explicit_session_and_zero_volume(self):
        state=VWAP()
        self.assertIsNone(state.update(20,20,20,0,session="a"))
        self.assertAlmostEqual(state.update(12,9,9,2,session="a"),10)
        self.assertAlmostEqual(state.update(14,11,11,1,session="a"),32/3)
        self.assertAlmostEqual(state.update(100,100,100,0,session="a"),32/3)
        self.assertIsNone(state.update(100,100,100,0,session="b"))
        self.assertAlmostEqual(state.update(30,30,30,5,session="b"),30)
        rows=[bar(0,10,10,10,2),bar(1,12,12,12,1),bar(2,30,30,30,5)]
        values=vwap(rows)
        self.assertAlmostEqual(values[-1],182/8)
        self.assertAlmostEqual(vwap(rows,session_key=lambda b:b.open_time.minute//2)[-1],30)

    def test_stream_batch_and_prefix_invariance(self):
        prices=[100+(i*13)%17/10 for i in range(80)]
        rows=[bar(i,p,volume=i%7) for i,p in enumerate(prices)]
        for model,batch in ((MACD,macd),(BollingerBands,bollinger),(LogVolatility,log_volatility)):
            with self.subTest(model=model.__name__):
                state=model()
                values=[state.update(p) for p in prices]
                self.assertEqual(values,batch(prices))
                self.assertEqual(values[:50],batch(prices[:50]))
                self.assertEqual(values,batch(prices+[1,999999])[:len(prices)])
        state=DMI()
        self.assertEqual([state.update(b.high,b.low,b.close) for b in rows],dmi(rows))
        self.assertEqual(dmi(rows)[:50],dmi(rows[:50]))
        state=RVOL()
        self.assertEqual([state.update(b.volume) for b in rows],rvol([b.volume for b in rows]))
        state=Volume()
        self.assertEqual([state.update(b.volume) for b in rows],volume([b.volume for b in rows]))
        key=lambda b:b.open_time.minute//8
        state=VWAP()
        self.assertEqual([state.update(b.high,b.low,b.close,b.volume,session=key(b)) for b in rows],
                         vwap(rows,session_key=key))
        self.assertEqual(vwap(rows,session_key=key)[:50],vwap(rows[:50],session_key=key))

    def test_invalid_parameters_and_inputs(self):
        for args in ((12,12,9),(30,26,9),(True,26,9),(12,26,0)):
            with self.assertRaises(ValueError):
                MACD(*args)
        for args in ((0,2),(20,-1),(20,float("nan"))):
            with self.assertRaises(ValueError):
                BollingerBands(*args)
        for model in (DMI,LogVolatility,RVOL):
            with self.assertRaises(ValueError):
                model(0)
        with self.assertRaises(ValueError):
            DMI(2,0)
        state=LogVolatility(2)
        state.update(100)
        for value in (0,-1,float("inf"),float("nan")):
            with self.assertRaises(ValueError):
                state.update(value)
        self.assertIsNone(state.update(110))
        for model in (Volume,RVOL):
            state=model()
            for value in (-1,float("nan"),float("inf")):
                with self.assertRaises(ValueError):
                    state.update(value)
        state=VWAP()
        self.assertEqual(state.update(10,10,10,1,session="a"),10)
        with self.assertRaises(ValueError):
            state.update(10,10,10,-1,session="b")
        self.assertEqual(state.update(10,10,10,0,session="a"),10)

    def test_screener_rvol_and_volatility_match_previous_formula(self):
        rows=[bar(i,100+(i*7)%13,volume=i%7) for i in range(80)]
        closes=[r.close for r in rows]
        metrics=technical_metrics(rows)
        self.assertAlmostEqual(metrics["rvol"],rows[-1].volume/(sum(r.volume for r in rows[-21:-1])/20))
        self.assertAlmostEqual(metrics["volatility"],pstdev([log(b/a) for a,b in zip(closes[-21:-1],closes[-20:])])*100)
        self.assertIsNone(technical_metrics(rows[:20])["rvol"])
        self.assertIsNone(technical_metrics(rows[:20])["volatility"])
        self.assertIsNotNone(technical_metrics(rows[:21])["rvol"])
        self.assertIsNotNone(technical_metrics(rows[:21])["volatility"])
