"""One-pass workload for all thirteen technical indicators."""
import argparse
from time import perf_counter

from app.technical import (
    ATR, DMI, EMA, MACD, RMA, RSI, RVOL, SMA, VWAP, WMA,
    BollingerBands, LogVolatility, Volume,
)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bars", type=int, default=129600)
    args = parser.parse_args()
    if args.bars < 34:
        parser.error("bars must be >= 34")
    averages = (SMA(20), EMA(20), WMA(20), RMA(14), RSI(14))
    atr, macd, dmi, bb = ATR(14), MACD(), DMI(), BollingerBands()
    volume, rvol, vwap, volatility = Volume(), RVOL(), VWAP(), LogVolatility()
    names = ("SMA20", "EMA20", "WMA20", "RMA14", "RSI14", "ATR14",
             "MACD", "Signal", "Histogram", "+DI14", "-DI14", "DX14", "ADX14",
             "BB basis", "BB upper", "BB lower", "Volume", "RVOL20", "VWAP", "Volatility20")
    counts = [0]*len(names)
    values = ()
    t = perf_counter()
    for i in range(args.bars):
        close = 100+(i*13)%173/10
        high, low, vol = close+1, close-1, 100+i%37
        m, d, b = macd.update(close), dmi.update(high, low, close), bb.update(close)
        values = (*[model.update(close) for model in averages], atr.update(high, low, close),
                  m.macd, m.signal, m.histogram, d.plus_di, d.minus_di, d.dx, d.adx,
                  b.basis, b.upper, b.lower, volume.update(vol), rvol.update(vol),
                  vwap.update(high, low, close, vol, session=i//1440), volatility.update(close))
        for j, value in enumerate(values):
            counts[j] += value is not None
    offsets = (19, 19, 19, 13, 14, 14, 25, 33, 33, 14, 14, 14, 27,
               19, 19, 19, 0, 20, 0, 20)
    assert counts == [args.bars-offset for offset in offsets]
    print(f"{args.bars} candles, 13 indicators, {perf_counter()-t:.3f}s")
    print("Last values:", ", ".join(f"{n}={v:.8f}" for n, v in zip(names, values)))


if __name__ == "__main__":
    main()
