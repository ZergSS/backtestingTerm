"""Sequential optimization with explicit research and sandbox budgets."""
from decimal import Context, ROUND_HALF_EVEN, localcontext
from time import monotonic
from typing import Literal

from pydantic import TypeAdapter

from app.backtest.data import FrozenModel
from app.backtest.runner import BacktestCancelled
from app.models.market import Exchange
from app.statistics import report
from app.strategies.isolated.host import run_isolated
from app.strategies.isolated.native_host import run_native, NativeRun, optimize_native
from app.strategies.isolated.protocol import SandboxError
from app.strategies.models import PythonDraft
from app.strategies.optimization import (OptimizationResult, PythonOptimizationSpec,
                                         Trial, HoldoutResult, WalkForwardResult, NativeOptimizationSummary, split_inputs, complete_holdout, rank_trials, score_trial)

MAX_PYTHON_BAR_EVALUATIONS = 2_000_000
MAX_PYTHON_SECONDS = 900


class PythonOptimizationResult(FrozenModel):
    format_version: Literal["1"] = "1"
    kind: Literal["python"] = "python"
    input_id: str
    template: PythonDraft
    spec: PythonOptimizationSpec
    trials: tuple[Trial, ...]
    ranking: tuple[int, ...]
    native_result: NativeOptimizationSummary | None = None
    holdout: HoldoutResult | None = None
    walk_forward_result: WalkForwardResult | None = None


RESULT_ADAPTER = TypeAdapter(PythonOptimizationResult | OptimizationResult)


def optimize_python(inputs, definition: PythonDraft, spec: PythonOptimizationSpec, *,
                    broker_socket, cancelled=None, progress=None, deadline=None, holdout_observer=None):
    if broker_socket is None:
        raise SandboxError("Python isolated runner broker unavailable")
    definition.validate_sweep(spec)
    if spec.walk_forward is not None:
        from app.strategies.walk_forward import optimize_walk_forward
        return optimize_walk_forward(inputs,definition,spec,broker_socket=broker_socket,cancelled=cancelled,progress=progress)
    indices=spec.indices()
    native=spec.optimizer=="native"
    if native and definition.engine!="backtesting":
        raise ValueError("Backtest.optimize requires a Backtesting.py project")
    evaluations=2*len(indices)+1 if native else len(indices)
    full=inputs
    validation=None
    if spec.holdout_start is not None:
        inputs,validation=split_inputs(full,spec.holdout_start)
    total=len(indices)+int(validation is not None)
    budget = spec.research_budget
    max_evaluations = budget.bar_evaluations if budget is not None else MAX_PYTHON_BAR_EVALUATIONS
    if len(inputs.dataset.candles)*evaluations+(len(validation.dataset.candles) if validation else 0)>max_evaluations:
        raise ValueError("Python optimization exceeds candle-evaluation budget")
    seconds = budget.time_limit_seconds if budget is not None else MAX_PYTHON_SECONDS
    if deadline is None:
        deadline = monotonic()+seconds if seconds else float("inf")

    def trial_seconds():
        # A long research budget never relaxes the individual sandbox deadline.
        return min(MAX_PYTHON_SECONDS, max(.01,deadline-monotonic()))

    def check():
        if cancelled and cancelled():
            return True
        if monotonic()>=deadline:
            raise SandboxError("Python optimization time limit exceeded")
        return False

    def evaluate(inputs,index,observer=None):
        params=definition.candidate_parameters(spec,index)
        remaining=trial_seconds()
        # Fresh approved sandbox each time. Any unexpected user-code/transport
        # failure aborts the sweep; never disguise it as a valid zero-return trial.
        if definition.engine=="backtesting":
            run=run_native(inputs,definition,broker_socket=broker_socket,parameters=params,
                           cancelled=check,total_seconds=remaining)
        else:
            run=run_isolated(inputs,definition.source,broker_socket=broker_socket,
                profile_image=definition.environment_image,parameters=params,
                signal_timeframe=definition.signal_timeframe,
                require_full_coverage=definition.require_full_coverage,
                cancelled=check,total_seconds=remaining)
        if isinstance(run,NativeRun):
            stats=run.native_report.statistics
            if observer is not None:
                observer(stats["curve"],inputs.account_config().balance)
        else:
            if observer is not None:
                observer(run.equity_history,inputs.account_config().balance)
            moex=run.instrument.exchange==Exchange.MOEX
            with localcontext(Context(prec=28,rounding=ROUND_HALF_EVEN)):
                stats=report(run.trades,run.equity_history,inputs.account_config().balance,
                    252 if moex else 365,"Europe/Moscow" if moex else "UTC",
                    curve_stride=max(1,len(run.equity_history)))
        return score_trial(spec,index,spec.values_at(index),run.run_id,stats)

    trials=[]
    if progress:
        progress(0,total)
    native_result=None
    if native:
        if check():
            raise BacktestCancelled()
        native_result=NativeOptimizationSummary.model_validate(optimize_native(
            inputs,definition,spec,broker_socket=broker_socket,cancelled=check,
            total_seconds=trial_seconds()))
    for index in indices:
        if check():
            raise BacktestCancelled()
        trials.append(evaluate(inputs,index))
        if progress:
            progress(len(trials),total)
    if check():
        raise BacktestCancelled()
    ranking=rank_trials(spec,trials)
    holdout=None
    if validation is not None:
        holdout=complete_holdout(full,validation,ranking,lambda segment,index:evaluate(segment,index,holdout_observer),check)
        if progress: progress(total,total)
    return PythonOptimizationResult(input_id=inputs.input_id,template=definition,spec=spec,
                                    trials=tuple(trials),ranking=ranking,native_result=native_result,holdout=holdout)
