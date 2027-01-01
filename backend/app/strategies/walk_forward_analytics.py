"""OOS-only chained index, exact observed drawdown and descriptive stability.

The index rescales independent accounts; it is not a continuous simulation.
No prices, trades, results or zero returns are invented for skipped windows.
"""
from collections import Counter
from datetime import timedelta
import csv
from decimal import Context, Decimal as D, ROUND_HALF_EVEN, localcontext
from io import StringIO
import json
from statistics import median
from typing import Literal

from pydantic import AwareDatetime

from app.backtest.data import FrozenModel

BUCKETS_PER_WINDOW = 200
BASE_INDEX = D(100)


class CurveSample(FrozenModel):
    window_index: int
    time: AwareDatetime
    equity_index: D
    drawdown_pct: D


class ValueFrequency(FrozenModel):
    value: D
    count: int


class ParameterStability(FrozenModel):
    axis_index: int
    distinct_values: int
    minimum: D
    maximum: D
    dominant_share_pct: D
    frequencies: tuple[ValueFrequency, ...]


class CombinationFrequency(FrozenModel):
    values: tuple[D, ...]
    count: int


class WalkForwardAnalytics(FrozenModel):
    version: Literal["1"] = "1"
    curve_status: Literal["complete", "partial", "nonpositive_equity", "no_evaluated_windows"]
    curve: tuple[CurveSample, ...]
    observed_points: int
    final_index: D | None
    compounded_return_pct: D | None
    max_drawdown_pct: D | None
    profitable_windows: int
    losing_windows: int
    flat_windows: int
    profitable_share_pct: D | None
    total_trades: int
    mean_is_return_pct: D | None
    mean_oos_return_pct: D | None
    median_oos_return_pct: D | None
    best_oos_return_pct: D | None
    worst_oos_return_pct: D | None
    worst_window_drawdown_pct: D | None
    is_daily_return_pct: D | None
    oos_daily_return_pct: D | None
    wfe_pct: D | None
    adjacent_comparisons: int
    parameter_changes: int
    parameters: tuple[ParameterStability, ...]
    combinations: tuple[CombinationFrequency, ...]


class OOSAccumulator:
    """Consume each winning OOS path once. Retain at most ~600 points/window.

    All points contribute to the risk calculation. Display samples retain
    each bucket's equity min/max and max drawdown (and both endpoints).
    """
    def __init__(self):
        self.current=self.peak=BASE_INDEX
        self.max_drawdown=D(0)
        self.samples=[]
        self.observed=0
        self.nonpositive=False
        self.indices=[]

    def add(self, window_index, points, initial_balance, cancelled=None):
        from app.backtest.runner import BacktestCancelled
        if not len(points) or initial_balance<=0:
            raise ValueError("Invalid OOS equity history")
        self.indices.append(window_index)
        self.observed+=len(points)
        if self.nonpositive:
            return
        stride=max(1,(len(points)+BUCKETS_PER_WINDOW-1)//BUCKETS_PER_WINDOW)
        with localcontext(Context(prec=28,rounding=ROUND_HALF_EVEN)):
            start=self.current
            bucket=[]
            def flush():
                if not bucket: return
                chosen={bucket[0][0]:bucket[0][1]} if bucket[0][0]==0 else {}
                for i,p in (min(bucket,key=lambda pair:pair[1].equity_index),
                            max(bucket,key=lambda pair:pair[1].equity_index),
                            max(bucket,key=lambda pair:pair[1].drawdown_pct)):
                    chosen[i]=p
                if bucket[-1][0]==len(points)-1:
                    chosen[bucket[-1][0]]=bucket[-1][1]
                self.samples.extend(chosen[i] for i in sorted(chosen))
                bucket.clear()
            for i,point in enumerate(points):
                if cancelled and cancelled():
                    raise BacktestCancelled()
                time,equity=(point["time"],point["equity"]) if isinstance(point,dict) else (point.time,point.equity)
                if i==0 and equity!=initial_balance:
                    raise ValueError("OOS equity path must begin with initial balance")
                if equity<=0:
                    # Negative or zero capital cannot support the assumed
                    # proportional reinvestment; never flip its sign or restart.
                    self.nonpositive=True
                    self.samples.clear()
                    return
                value=start*(equity/initial_balance)
                self.peak=max(self.peak,value)
                dd=(self.peak-value)/self.peak*100
                self.max_drawdown=max(self.max_drawdown,dd)
                bucket.append((i,CurveSample(window_index=window_index,time=time,equity_index=value,drawdown_pct=dd)))
                self.current=value
                if len(bucket)>=stride:
                    flush()
            flush()

    def summarize(self, windows):
        evaluated=[w for w in windows if w.holdout.trial is not None]
        if self.indices!=[w.index for w in evaluated]:
            raise ValueError("OOS equity path does not match evaluated windows")
        with localcontext(Context(prec=28,rounding=ROUND_HALF_EVEN)):
            return self._summarize(windows,evaluated)

    def _summarize(self, windows, evaluated):
        if not evaluated: status="no_evaluated_windows"
        elif self.nonpositive: status="nonpositive_equity"
        elif len(evaluated)!=len(windows): status="partial"
        else: status="complete"
        available=status in ("complete","partial")
        oos=[w.holdout.trial.return_pct for w in evaluated]
        training=[next(t for t in w.trials if t.index==w.holdout.trial.index).return_pct for w in evaluated]
        def mean(values): return sum(values,D(0))/len(values) if values else None
        def daily(values,minutes): return sum(values,D(0))*1440/sum(minutes) if minutes else None
        def duration(a,b): return D((b-a)//timedelta(minutes=1))
        is_daily=daily(training,[duration(w.holdout.training_start,w.holdout.start) for w in evaluated])
        oos_daily=daily(oos,[duration(w.holdout.start,w.holdout.end) for w in evaluated])
        combinations=Counter(w.holdout.trial.values for w in evaluated)
        params=[]
        if evaluated:
            for i in range(len(evaluated[0].holdout.trial.values)):
                freq=Counter(w.holdout.trial.values[i] for w in evaluated)
                params.append(ParameterStability(axis_index=i,distinct_values=len(freq),minimum=min(freq),
                    maximum=max(freq),dominant_share_pct=D(max(freq.values()))*100/len(evaluated),
                    frequencies=tuple(ValueFrequency(value=v,count=n) for v,n in sorted(freq.items()))))
        adjacent=[(a,b) for a,b in zip(windows,windows[1:]) if a.holdout.trial is not None and b.holdout.trial is not None]
        wins=sum(v>0 for v in oos)
        return WalkForwardAnalytics(curve_status=status,curve=tuple(self.samples) if available else (),
            observed_points=self.observed,final_index=self.current if available else None,
            compounded_return_pct=self.current-BASE_INDEX if available else None,
            max_drawdown_pct=self.max_drawdown if available else None,
            profitable_windows=wins,losing_windows=sum(v<0 for v in oos),flat_windows=sum(v==0 for v in oos),
            profitable_share_pct=D(wins)*100/len(oos) if oos else None,
            total_trades=sum(w.holdout.trial.trade_count for w in evaluated),
            mean_is_return_pct=mean(training),mean_oos_return_pct=mean(oos),
            median_oos_return_pct=median(oos) if oos else None,
            best_oos_return_pct=max(oos,default=None),worst_oos_return_pct=min(oos,default=None),
            worst_window_drawdown_pct=max((w.holdout.trial.max_drawdown_pct for w in evaluated),default=None),
            is_daily_return_pct=is_daily,oos_daily_return_pct=oos_daily,
            wfe_pct=oos_daily/is_daily*100 if is_daily is not None and is_daily>0 else None,
            adjacent_comparisons=len(adjacent),parameter_changes=sum(a.holdout.trial.values!=b.holdout.trial.values for a,b in adjacent),
            parameters=tuple(params),combinations=tuple(CombinationFrequency(values=v,count=n) for v,n in sorted(combinations.items())))


def analytics_csv(wf, kind):
    """Bounded export from a persisted result; no strategy rerun."""
    buf=StringIO(newline="")
    out=csv.writer(buf)
    a=wf.analytics
    if kind=="walk-forward":
        out.writerow(["window","is_start_utc","oos_start_utc","oos_end_utc","winner_index","parameters_json",
                      "is_return_pct","oos_return_pct","oos_drawdown_pct","oos_trade_count","oos_status"])
        for w in wf.windows:
            t=w.holdout.trial
            train=next((x for x in w.trials if w.holdout.trial and x.index==w.holdout.trial.index),None)
            out.writerow([w.index+1,w.holdout.training_start.isoformat(),w.holdout.start.isoformat(),w.holdout.end.isoformat(),
                t.index if t else None,json.dumps([str(v) for v in t.values]) if t else None,
                train.return_pct if train else None,t.return_pct if t else None,t.max_drawdown_pct if t else None,
                t.trade_count if t else None,t.status if t else "skipped"])
    elif kind=="oos-curve":
        out.writerow(["window","time_utc","equity_index","drawdown_pct"])
        for p in a.curve:
            out.writerow([p.window_index+1,p.time.isoformat(),p.equity_index,p.drawdown_pct])
    elif kind=="walk-forward-summary":
        out.writerow(["metric","value"])
        for k in ("evaluated_windows","skipped_windows","unused_tail_minutes"):
            out.writerow([k,getattr(wf,k)])
        for k,v in a.model_dump(mode="json",exclude={"curve","parameters","combinations"}).items():
            out.writerow([k,v])
        for i,p in enumerate(a.parameters):
            out.writerow([f"axis_{i}_distinct_values",p.distinct_values])
            out.writerow([f"axis_{i}_dominant_share_pct",p.dominant_share_pct])
            for f in p.frequencies: out.writerow([f"axis_{i}_frequency_{f.value}",f.count])
        for c in a.combinations:
            out.writerow(["combination_"+json.dumps([str(v) for v in c.values]),c.count])
    else:
        raise ValueError("Unknown Walk-Forward export")
    return buf.getvalue().encode("utf-8-sig")
