from datetime import UTC, datetime, timedelta
from random import Random
from unittest import TestCase

from app.indicators import IchimokuRequest, ichimoku as api_ichimoku
from app.models.market import Candle, Exchange, Timeframe
from app.screener import technical_metrics
from app.technical import (
    Ichimoku, SMA, VWAP, ClosedTimeframeStream, TimeframeIndicator, calendar_day_key, ichimoku, ichimoku_plot,
)
from app.replay.aggregator import TimeframeAggregator

START = datetime(2025, 12, 1, tzinfo=UTC)
MINUTE = timedelta(minutes=1)


def bar(i, close=None, *, start=START, seconds=60):
    close = 100+i if close is None else close
    opened = start+timedelta(seconds=i*seconds)
    return Candle(open_time=opened, close_time=opened+timedelta(seconds=seconds),
                  open=close-.5, high=close+1, low=close-1, close=close, volume=i+1)


def reference_plot(rows, tenkan, kijun, span_b, displacement):
    result = {key: [] for key in ("tenkan", "kijun", "span_a", "span_b", "chikou")}
    def mid(i, n):
        if i+1 < n:
            return None
        window = rows[i+1-n:i+1]
        return (max(r.high for r in window)+min(r.low for r in window))/2
    for i, row in enumerate(rows):
        t, k, b = mid(i, tenkan), mid(i, kijun), mid(i, span_b)
        a = (t+k)/2 if t is not None and k is not None else None
        for key, index, value in (("tenkan", i, t), ("kijun", i, k),
                                  ("span_a", i+displacement, a), ("span_b", i+displacement, b),
                                  ("chikou", i-displacement, row.close)):
            if index >= 0 and value is not None:
                result[key].append(dict(index=index, source=i, value=value))
    return result


class IchimokuTests(TestCase):
    def test_api_exact_legacy_shape_and_offsets(self):
        rng = Random(23)
        rows = [bar(i, rng.uniform(10, 200)) for i in range(120)]
        for t, k, b, d in ((9,26,52,26), (3,1,7,2), (1,1,1,1), (12,4,50,100)):
            with self.subTest(periods=(t,k,b,d)):
                expected = reference_plot(rows,t,k,b,d)
                self.assertEqual(ichimoku_plot(rows,t,k,b,d), expected)
                request = IchimokuRequest(bars=[r.model_dump() for r in rows],
                                          tenkan=t,kijun=k,span_b=b,displacement=d)
                self.assertEqual(api_ichimoku(request), expected)
        self.assertEqual(ichimoku_plot([]), reference_plot([],9,26,52,26))

    def test_cloud_availability_and_exact_warmup(self):
        points = ichimoku([bar(i) for i in range(100)])
        self.assertIsNone(points[7].tenkan)
        self.assertEqual(points[8].tenkan, 104)
        self.assertEqual(points[25].kijun, 112.5)
        self.assertIsNone(points[50].span_b)
        self.assertEqual(points[51].span_b, 125.5)
        self.assertIsNone(points[76].cloud_b)
        self.assertEqual(points[77].cloud_b, points[51].span_b)
        self.assertEqual(points[77].cloud_a, points[51].span_a)
        self.assertEqual(points[77].cloud_source, 51)
        self.assertEqual(points[77].chikou, 177)

    def test_stream_batch_prefix_and_invalid_bar(self):
        rows = [bar(i, 100+i%7) for i in range(100)]
        state = Ichimoku()
        points = [state.update(b.high,b.low,b.close) for b in rows]
        self.assertEqual(points, ichimoku(rows))
        self.assertEqual(points[:60], ichimoku(rows[:60]))
        self.assertEqual(points, ichimoku(rows+[bar(100,99999)])[:100])
        projection = ichimoku_plot(rows)
        prefix = ichimoku_plot(rows[:60])
        for key in projection:
            self.assertEqual(prefix[key], [p for p in projection[key] if p["source"]<60])
        with self.assertRaises(ValueError):
            state.update(10,12,11)
        self.assertEqual(state.update(10,8,9).source_index,100)
        with self.assertRaises(ValueError):
            Ichimoku(displacement=0)

    def test_screener_cloud_parity(self):
        for rows in ([bar(i) for i in range(80)],
                     [bar(i,200-i) for i in range(80)],
                     [bar(i,100) for i in range(80)]):
            self.assertIsNone(technical_metrics(rows[:77])["ichimoku"])
            plot = reference_plot(rows,9,26,52,26)
            a,b = (next(p["value"] for p in plot[s] if p["index"]==79) for s in ("span_a","span_b"))
            expected = "above" if rows[-1].close>max(a,b) else "below" if rows[-1].close<min(a,b) else "inside"
            self.assertEqual(technical_metrics(rows)["ichimoku"], expected)


class TimeframeTests(TestCase):
    def test_only_closed_buckets_and_indicator_warmup(self):
        sma = SMA(2)
        stream = ClosedTimeframeStream(Exchange.BYBIT,Timeframe.M5)
        indicator = TimeframeIndicator(stream,lambda c:sma.update(c.close))
        for i in range(4):
            self.assertEqual(indicator.ingest(bar(i)),())
        first, = indicator.ingest(bar(4))
        self.assertIsNone(first.value)
        self.assertTrue(first.bar.full_coverage)
        self.assertEqual(first.bar.candle.open,99.5)
        self.assertEqual(first.bar.candle.high,105)
        self.assertEqual(first.bar.candle.low,99)
        self.assertEqual(first.bar.candle.volume,15)
        self.assertEqual(first.bar.available_at,START+5*MINUTE)
        for i in range(5,9):
            self.assertEqual(indicator.ingest(bar(i)),())
        second, = indicator.ingest(bar(9))
        self.assertEqual(second.value,106.5)
        self.assertEqual(indicator.advance(START+10*MINUTE),())
        self.assertEqual(indicator.ingest(bar(10)),())

    def test_sparse_buckets_and_gap_without_synthetic_bars(self):
        stream = ClosedTimeframeStream(Exchange.BYBIT,Timeframe.M5)
        self.assertEqual(stream.ingest(bar(1)),())
        self.assertEqual(stream.ingest(bar(3)),())
        self.assertEqual(stream.advance(START+4*MINUTE),())
        first, = stream.advance(START+10*MINUTE)
        self.assertEqual(first.observed_bars,2)
        self.assertEqual(first.expected_bars,5)
        self.assertFalse(first.full_coverage)
        self.assertEqual(first.candle.close_time,START+5*MINUTE)
        self.assertEqual(first.available_at,START+10*MINUTE)
        self.assertEqual(stream.advance(START+20*MINUTE),())
        self.assertEqual(stream.ingest(bar(20)),())
        self.assertEqual(stream.advance(START+24*MINUTE),())
        strict = ClosedTimeframeStream(Exchange.BYBIT,Timeframe.M5,require_full_coverage=True)
        strict.ingest(bar(1))
        self.assertEqual(strict.advance(START+5*MINUTE),())
        self.assertEqual(strict.advance(START+20*MINUTE),())

    def test_gap_caught_on_next_input_without_backdating(self):
        stream = ClosedTimeframeStream(Exchange.BYBIT,Timeframe.M5)
        stream.ingest(bar(0))
        first, = stream.ingest(bar(11))
        self.assertEqual(first.candle.close_time,START+5*MINUTE)
        self.assertEqual(first.available_at,START+12*MINUTE)
        self.assertEqual(first.candle.close,100)
        second, = stream.ingest(bar(14))
        self.assertEqual(second.candle.close,114)
        self.assertEqual(second.observed_bars,2)

    def test_moex_calendar_boundaries_and_month_rollover(self):
        # Moscow midnight is 21:00 UTC on preceding date.
        anchor = datetime(2025,12,31,20,59,tzinfo=UTC)
        stream = ClosedTimeframeStream(Exchange.MOEX,Timeframe.MONTH)
        result, = stream.ingest(bar(0,start=anchor))
        self.assertEqual(result.candle.open_time,datetime(2025,11,30,21,tzinfo=UTC))
        self.assertEqual(result.candle.close_time,datetime(2025,12,31,21,tzinfo=UTC))
        self.assertEqual(result.expected_bars,31*1440)
        self.assertFalse(result.full_coverage)
        self.assertEqual(stream.ingest(bar(1,start=anchor)),())
        bybit = ClosedTimeframeStream(Exchange.BYBIT,Timeframe.D1)
        self.assertEqual(bybit.ingest(bar(0,start=anchor)),())
        day, = bybit.advance(datetime(2026,1,1,tzinfo=UTC))
        self.assertEqual(day.candle.open_time,datetime(2025,12,31,tzinfo=UTC))

    def test_vwap_explicit_exchange_calendar_day(self):
        before=datetime(2025,12,1,20,59,tzinfo=UTC)
        after=before+MINUTE
        self.assertNotEqual(calendar_day_key(Exchange.MOEX,before),calendar_day_key(Exchange.MOEX,after))
        self.assertEqual(calendar_day_key(Exchange.BYBIT,before),calendar_day_key(Exchange.BYBIT,after))
        for exchange, expected in ((Exchange.MOEX,20),(Exchange.BYBIT,15)):
            state=VWAP()
            state.update(10,10,10,1,session=calendar_day_key(exchange,before))
            self.assertEqual(state.update(20,20,20,1,session=calendar_day_key(exchange,after)),expected)

    def test_invalid_future_overlap_late_and_rewind(self):
        stream = ClosedTimeframeStream(Exchange.BYBIT,Timeframe.M5)
        with self.assertRaises(ValueError):
            stream.ingest(bar(0),START)
        stream.ingest(bar(0))
        with self.assertRaises(ValueError):
            stream.ingest(bar(0))
        stream.advance(START+3*MINUTE)
        with self.assertRaises(ValueError):
            stream.ingest(bar(1))
        with self.assertRaises(ValueError):
            stream.advance(START+2*MINUTE)
        with self.assertRaises(ValueError):
            stream.ingest(bar(4,seconds=30))
        with self.assertRaises(ValueError):
            ClosedTimeframeStream(Exchange.BYBIT,Timeframe.S30)
        with self.assertRaises(ValueError):
            ClosedTimeframeStream(Exchange.BYBIT,Timeframe.M5,base_seconds=0)
        self.assertEqual(stream.ingest(bar(3)),())

    def test_30s_replay_parity_and_prefix(self):
        rows=[bar(i,seconds=30) for i in range(35)]
        def collect(rows):
            stream=ClosedTimeframeStream(Exchange.BYBIT,Timeframe.M5,30)
            return [x for r in rows for x in stream.ingest(r)]
        full=collect(rows)
        self.assertEqual(full[:2],collect(rows[:20]))
        replay=TimeframeAggregator(Exchange.BYBIT,Timeframe.M5,30)
        for r in rows:
            replay.ingest(r,r.close_time)
        self.assertEqual([x.candle for x in full],
                         [x.candle for x in replay.snapshot(rows[-1].close_time) if x.closed])
        self.assertEqual([x.observed_bars for x in full],[10,10,10])

    def test_ichimoku_on_higher_timeframe_never_uses_partial(self):
        model=Ichimoku(1,2,2,1)
        indicator=TimeframeIndicator(ClosedTimeframeStream(Exchange.BYBIT,Timeframe.M5),
                                    lambda c:model.update(c.high,c.low,c.close))
        points=[p for i in range(14) for p in indicator.ingest(bar(i))]
        self.assertEqual(len(points),2)
        self.assertIsNone(points[0].value.kijun)
        self.assertEqual(points[1].value.source_index,1)
        self.assertIsNone(points[1].value.cloud_b)
        point,=indicator.ingest(bar(14))
        self.assertEqual(point.value.cloud_source,1)
        self.assertEqual(point.value.cloud_b,points[1].value.span_b)
