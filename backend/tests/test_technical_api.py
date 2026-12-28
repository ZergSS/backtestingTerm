from datetime import UTC, datetime, timedelta
from unittest import TestCase
from pydantic import ValidationError

from app.models.market import Candle
from app.technical import sma, ema, wma, rma, rsi, atr, rvol, log_volatility, macd, dmi, bollinger, ichimoku
from app.technical.api import IndicatorRequest, calculate_indicators

START = datetime(2025,12,1,20,30,tzinfo=UTC)
MINUTE = timedelta(minutes=1)
KINDS = ("sma","ema","wma","rma","rsi","atr","rvol","volatility",
         "macd","dmi","bollinger","volume","vwap","ichimoku")


def candle(i, close=None):
    value = 100+i%7 if close is None else close
    return Candle(open_time=START+i*MINUTE,close_time=START+(i+1)*MINUTE,
                  open=value,high=value+1,low=value-1,close=value,volume=i%5+1)


def request(rows, indicators=None, exchange="bybit", as_of=None):
    return IndicatorRequest(exchange=exchange,as_of=as_of or START+1000*MINUTE,bars=rows,
                            indicators=indicators if indicators is not None else
                            [dict(id=k,kind=k) for k in KINDS])


class TechnicalAPITests(TestCase):
    def test_all_indicators_match_core_and_preserve_warmup(self):
        rows=[candle(i) for i in range(90)]
        closes=[r.close for r in rows]
        result=calculate_indicators(request(rows))
        self.assertEqual(result["bars"],90)
        values=result["indicators"]
        self.assertEqual(set(values),set(KINDS))
        for kind,ref in (("sma",sma(closes,20)),("ema",ema(closes,20)),("wma",wma(closes,20)),
                         ("rma",rma(closes,14)),("rsi",rsi(closes,14)),("atr",atr(rows,14)),
                         ("rvol",rvol([r.volume for r in rows],20)),("volatility",log_volatility(closes,20)),
                         ("volume",[r.volume for r in rows])):
            self.assertEqual(values[kind]["lines"]["value"],ref)
        for kind,reference,keys in (("macd",macd(closes),("macd","signal","histogram")),
                                    ("dmi",dmi(rows),("plus_di","minus_di","adx")),
                                    ("bollinger",bollinger(closes),("basis","upper","lower")),
                                    ("ichimoku",ichimoku(rows),("tenkan","kijun","span_a","span_b","chikou","cloud_a","cloud_b"))):
            for key in keys:
                self.assertEqual(values[kind]["lines"][key],[getattr(p,key) for p in reference])
        for item in values.values():
            self.assertTrue(all(len(line)==len(rows) for line in item["lines"].values()))

    def test_distinct_instances_and_custom_settings(self):
        rows=[candle(i) for i in range(10)]
        values=calculate_indicators(request(rows,[{"id":"a","kind":"sma","period":2},
                                                   {"id":"b","kind":"sma","period":4},
                                                   {"id":"c","kind":"bollinger","period":2,"multiplier":0}]))["indicators"]
        self.assertIsNotNone(values["a"]["lines"]["value"][1])
        self.assertIsNone(values["b"]["lines"]["value"][1])
        self.assertEqual(values["c"]["lines"]["basis"],values["c"]["lines"]["upper"])

    def test_prefix_invariance_and_empty_data(self):
        rows=[candle(i) for i in range(90)]
        earlier=calculate_indicators(request(rows[:80]))["indicators"]
        later=calculate_indicators(request(rows+[candle(90,99999)]))["indicators"]
        for key in KINDS:
            for name,line in earlier[key]["lines"].items():
                self.assertEqual(line,later[key]["lines"][name][:80])
        for entry in calculate_indicators(request([]))["indicators"].values():
            self.assertTrue(all(not line for line in entry["lines"].values()))

    def test_vwap_resets_on_explicit_exchange_calendar_day(self):
        rows=[candle(29,10),candle(30,20)]
        spec=[{"id":"v","kind":"vwap"}]
        for exchange,expected in (("moex",20),("bybit", (5*10+1*20)/6)):
            values=calculate_indicators(request(rows,spec,exchange))["indicators"]["v"]["lines"]["value"]
            self.assertAlmostEqual(values[-1],expected)

    def test_invalid_parameters_and_ids(self):
        for indicators in ([{"id":"x","kind":"sma","period":0}],
                           [{"id":"x","kind":"sma","period":True}],
                           [{"id":"x","kind":"sma","period":501}],
                           [{"id":"x","kind":"macd","fast":26,"slow":12}],
                           [{"id":"x","kind":"bollinger","multiplier":-1}],
                           [{"id":"x","kind":"volume","period":5}],
                           [{"id":"x","kind":"unknown"}],
                           [{"id":"x","kind":"sma"},{"id":"x","kind":"ema"}],
                           [],[{"id":str(i),"kind":"sma"} for i in range(15)]):
            with self.subTest(indicators=indicators),self.assertRaises(ValidationError):
                request([],indicators)

    def test_reject_future_overlap_and_unordered_inputs(self):
        for rows,as_of in (([candle(1)],START+MINUTE),
                           ([candle(0),candle(0)],START+2*MINUTE),
                           ([candle(1),candle(0)],START+2*MINUTE)):
            with self.assertRaises(ValidationError):
                request(rows,as_of=as_of)
        self.assertEqual(calculate_indicators(request([candle(0)],as_of=START+MINUTE))["bars"],1)
