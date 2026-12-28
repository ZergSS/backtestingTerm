"""One-pass synthetic indicator workload, no history arrays or network calls."""
import argparse
from time import perf_counter

from app.technical import ATR, EMA, RMA, RSI, SMA, WMA


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bars", type=int, default=129600)
    args = parser.parse_args()
    if args.bars < 20:
        parser.error("bars must be >= 20")
    models = (SMA(20), EMA(20), WMA(20), RMA(14), RSI(14))
    atr = ATR(14)
    names = ("SMA20", "EMA20", "WMA20", "RMA14", "RSI14", "ATR14")
    count = [0]*len(names)
    values = ()
    t = perf_counter()
    for i in range(args.bars):
        close = 100+(i*13)%173/10
        values = (*[m.update(close) for m in models],
                  atr.update(close+1, close-1, close))
        for j,value in enumerate(values):
            count[j] += value is not None
    assert count == [args.bars-19]*3 + [args.bars-13, args.bars-14, args.bars-14]
    print(f"{args.bars} candles, {len(names)} indicators, {perf_counter()-t:.3f}s")
    print("Last values:", ", ".join(f"{n}={v:.8f}" for n,v in zip(names,values)))


if __name__ == "__main__":
    main()
