"""Container-side native Backtesting.py execution; never imported by the API."""
from importlib import import_module, metadata
import math
import re

MAX_BARS = 60000
MAX_TRADES = 20000
PAGE = 200
BAR_BATCH = 1000


def strategy_base():
    version = metadata.version("backtesting")
    if not re.fullmatch(r"0\.6\.(?:[5-9]|[1-9][0-9]+)", version):
        raise ValueError("Backtesting.py version must be >=0.6.5,<0.7")
    from backtesting import Strategy
    return Strategy


def number(value):
    value = float(value)
    if not math.isfinite(value) or abs(value) > 1e15:
        raise ValueError("Nonfinite or out-of-range native result")
    return value


class NativeSession:
    def __init__(self, data):
        if set(data) != {"module", "class_name", "cash", "commission", "warmup_bars"}:
            raise ValueError("Invalid native initialization")
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*(\.[A-Za-z_][A-Za-z0-9_]*){0,7}", data["module"]) or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,79}", data["class_name"]):
            raise ValueError("Invalid entry point")
        self.base = strategy_base()
        self.cls = getattr(import_module(data["module"]), data["class_name"])
        if self.cls is self.base or not isinstance(self.cls,type) or not issubclass(self.cls,self.base):
            raise ValueError("Expected backtesting.Strategy subclass")
        self.cash, self.commission = number(data["cash"]), number(data["commission"])
        self.warmup = data["warmup_bars"]
        if self.cash <= 0 or not 0 <= self.commission <= .01 or type(self.warmup) is not int or not 0 <= self.warmup < MAX_BARS:
            raise ValueError("Invalid native settings")
        self.rows = []
        self.equity = self.trades = None

    def bars(self, data):
        rows = data.get("rows")
        if set(data) != {"rows"} or not isinstance(rows,list) or not 0 < len(rows) <= BAR_BATCH or self.equity is not None or len(self.rows)+len(rows)>MAX_BARS:
            raise ValueError("Invalid native bar batch")
        for row in rows:
            if not isinstance(row,list) or len(row)!=6 or type(row[0]) is not int or (self.rows and row[0]<=self.rows[-1][0]):
                raise ValueError("Invalid native candle order")
            stamp, o,h,l,c,v = row[0], *(number(x) for x in row[1:])
            if min(o,h,l,c)<=0 or l>min(o,c) or h<max(o,c) or v<0:
                raise ValueError("Invalid native candle values")
            self.rows.append((stamp,o,h,l,c,v))
        return {"received":len(self.rows)}

    def run(self, parameters=None):
        from backtesting import Backtest
        import pandas as pd
        if self.equity is not None or len(self.rows)-self.warmup<3:
            raise ValueError("Need at least three trading candles")
        parameters={} if parameters is None else parameters
        if not isinstance(parameters,dict) or len(parameters)>8:
            raise ValueError("Invalid native parameters")
        for key,value in parameters.items():
            if not isinstance(key,str) or not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{0,63}",key):
                raise ValueError("Invalid native parameter name")
            if type(value) not in (int,float) or not math.isfinite(value) or abs(value)>10**12:
                raise ValueError("Invalid native numeric parameter")
            # Only numeric attributes declared by the user's strategy hierarchy,
            # never library internals or methods.
            default=None
            for cls in self.cls.__mro__:
                if cls is self.base:
                    break
                if key in vars(cls):
                    default=vars(cls)[key]
                    break
            if type(default) not in (int,float):
                raise ValueError(f"Unknown numeric strategy parameter: {key}")
            if type(default) is int and type(value) is not int:
                raise ValueError(f"Integer strategy parameter required: {key}")
        frame = pd.DataFrame(self.rows,columns=["Time","Open","High","Low","Close","Volume"])
        frame.index=pd.to_datetime(frame.pop("Time"),unit="s",utc=True)
        warmup = self.warmup
        last_bar = len(self.rows)
        # The library sees the whole input in init(), as in standalone
        # Backtesting.py. next() is only called on the requested trading period.
        class TradingOnly(self.cls):
            def init(self):
                super().init()
                if self.orders or self.trades:
                    raise ValueError("Orders in init() are not supported")

            def next(self):
                if warmup<len(self.data)<last_bar:
                    super().next()

        stats = Backtest(frame,TradingOnly,cash=self.cash,commission=self.commission,
                         margin=1,trade_on_close=False,hedging=False,exclusive_orders=False,
                         finalize_trades=True).run(**parameters)
        equity = stats["_equity_curve"]["Equity"]
        trades = stats["_trades"]
        if len(equity)!=len(self.rows) or len(trades)>MAX_TRADES:
            raise ValueError("Native result exceeds limits")
        self.equity = [number(x) for x in equity.iloc[warmup:]]
        self.trades = [[int(t.EntryBar),int(t.ExitBar),number(t.Size),number(t.EntryPrice),
                        number(t.ExitPrice),number(t.PnL),number(t.Commission)]
                       for t in trades.itertuples(index=False)]
        self.open_count = len(stats["_strategy"].trades)
        return {"equity_count":len(self.equity),"trade_count":len(self.trades),
                "open_count":self.open_count,"version":metadata.version("backtesting")}

    def page(self, data):
        if self.equity is None or set(data)!={"series","offset"} or data["series"] not in ("equity","trades") or type(data["offset"]) is not int or data["offset"]<0:
            raise ValueError("Invalid native result page")
        rows = self.equity if data["series"]=="equity" else self.trades
        offset = data["offset"]
        return {"rows":rows[offset:offset+PAGE]}
