"""One-pass Ichimoku on base candles and completed 5m candles."""
import argparse
from datetime import UTC, datetime, timedelta
from time import perf_counter

from app.models.market import Candle, Exchange, Timeframe
from app.technical import ClosedTimeframeStream, Ichimoku, TimeframeIndicator


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bars", type=int, default=129600)
    args = parser.parse_args()
    if args.bars < 390:
        parser.error("bars must be >= 390")
    base = Ichimoku()
    higher = Ichimoku()
    stream = TimeframeIndicator(ClosedTimeframeStream(Exchange.BYBIT,Timeframe.M5),
                                lambda bar: higher.update(bar.high,bar.low,bar.close))
    start = datetime(2025,1,1,tzinfo=UTC)
    minute = timedelta(minutes=1)
    count = 0
    last_higher = None
    t = perf_counter()
    for i in range(args.bars):
        close = 100+(i*13)%173/10
        opened = start+i*minute
        bar = Candle(open_time=opened,close_time=opened+minute,open=close,
                     high=close+1,low=close-1,close=close,volume=100+i%37)
        last_base = base.update(bar.high,bar.low,bar.close)
        for point in stream.ingest(bar):
            assert point.bar.full_coverage and point.bar.available_at == bar.close_time
            count += 1
            last_higher = point.value
    assert count == args.bars//5
    assert last_higher is not None
    print(f"{args.bars} base candles, {count} closed 5m candles, {perf_counter()-t:.3f}s")
    print(f"1m cloud: A={last_base.cloud_a:.8f}, B={last_base.cloud_b:.8f}; "
          f"5m cloud: A={last_higher.cloud_a:.8f}, B={last_higher.cloud_b:.8f}")


if __name__ == "__main__":
    main()
