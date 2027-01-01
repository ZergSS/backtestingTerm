"""Chronological, non-overlapping OOS windows on one frozen history."""
from bisect import bisect_left
from time import monotonic

from app.backtest.runner import BacktestCancelled
from app.strategies import optimization as visual
from app.strategies import python_optimization as python
from app.strategies.isolated.protocol import SandboxError
from app.strategies.walk_forward_analytics import OOSAccumulator

MAX_VISUAL_WALK_FORWARD_TRIALS = 512
MAX_PYTHON_WALK_FORWARD_TRIALS = 128


def progress_total(spec, start, end):
    count=spec.trial_count
    if spec.walk_forward is None:
        return count+int(spec.holdout_start is not None)
    return (count+1)*len(spec.walk_forward.periods(start,end))


def optimize_walk_forward(inputs, definition, spec, *, broker_socket=None, cancelled=None, progress=None,worker_limit=None):
    if spec.walk_forward is None:
        raise ValueError("Missing Walk-Forward specification")
    dataset=inputs.dataset
    windows=spec.walk_forward.periods(dataset.start,dataset.end)
    is_python=isinstance(spec,visual.PythonOptimizationSpec)
    trials=spec.trial_count
    steps=trials+1
    total=steps*len(windows)
    native=is_python and spec.optimizer=="native"
    count_factor=2*trials+1 if native else trials
    cap=MAX_PYTHON_WALK_FORWARD_TRIALS if is_python else MAX_VISUAL_WALK_FORWARD_TRIALS
    extended=spec.research_budget if is_python else None
    if extended: cap=visual.MAX_EXTENDED_PYTHON_TRIALS
    if len(windows)*(count_factor+1)>cap:
        raise ValueError("Walk-Forward exceeds total run budget")
    seconds=extended.time_limit_seconds if extended else python.MAX_PYTHON_SECONDS
    deadline=monotonic()+seconds if is_python and seconds else (float("inf") if is_python else None)
    def check():
        if cancelled and cancelled():
            raise BacktestCancelled()
        if deadline is not None and monotonic()>=deadline:
            raise SandboxError("Python Walk-Forward time limit exceeded")

    # Count actual candles, not elapsed calendar time (MOEX gaps). Refuse
    # empty windows and excessive total work before executing any strategy.
    starts=[c.open_time for c in dataset.candles]
    def count(start,end):
        return bisect_left(starts,end)-bisect_left(starts,start)
    duration=dataset.start-dataset.warmup_start
    budget=0
    for window in windows:
        check()
        if not count(window.start,window.split) or not count(window.split,window.end):
            raise ValueError(f"Walk-Forward window {window.index+1} has no trading candles in a segment")
        budget+=count(window.start-duration,window.split)*count_factor+count(window.split-duration,window.end)
    if budget>(extended.bar_evaluations if extended else python.MAX_PYTHON_BAR_EVALUATIONS if is_python else visual.MAX_BAR_EVALUATIONS):
        raise ValueError("Walk-Forward exceeds total candle-evaluation budget")
    results=[]
    analytics=OOSAccumulator()
    for window in windows:
        check()
        warmup=window.start-duration
        # The window includes only its own IS + OOS, not subsequent history.
        segment=visual.slice_input(inputs,warmup,window.start,window.end)
        child=spec.model_copy(update={"walk_forward":None,"holdout_start":window.split})
        offset=window.index*steps
        def update(n,_):
            if progress and (offset==0 or n>0): progress(offset+n,total)
        def observe(points,balance):
            analytics.add(window.index,points,balance,cancelled)
        if is_python:
            result=python.optimize_python(segment,definition,child,broker_socket=broker_socket,
                cancelled=cancelled,progress=update,deadline=deadline,holdout_observer=observe,worker_limit=worker_limit)
        else:
            result=visual.optimize_visual(segment,definition,child,cancelled=cancelled,progress=update,holdout_observer=observe)
        results.append(visual.WalkForwardWindow(index=window.index,input_id=result.input_id,
            training_warmup_start=warmup,trials=result.trials,ranking=result.ranking,holdout=result.holdout,
            native_result=getattr(result,"native_result",None),pareto_front=result.pareto_front))
    check()
    evaluated=sum(w.holdout.trial is not None for w in results)
    wf=visual.WalkForwardResult(windows=tuple(results),evaluated_windows=evaluated,
        skipped_windows=len(results)-evaluated,
        unused_tail_minutes=int((dataset.end-windows[-1].end).total_seconds()//60),analytics=analytics.summarize(results))
    cls=python.PythonOptimizationResult if is_python else visual.OptimizationResult
    # No global ranking: order and selection are meaningful only within a window.
    return cls(input_id=inputs.input_id,template=definition,spec=spec,trials=(),ranking=(),walk_forward_result=wf)
