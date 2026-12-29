"""Sequential bounded optimization; the API never imports user code."""
from decimal import Context, ROUND_HALF_EVEN, localcontext
from time import monotonic
from typing import Literal

from pydantic import TypeAdapter

from app.backtest.data import FrozenModel
from app.backtest.runner import BacktestCancelled
from app.models.market import Exchange
from app.statistics import report
from app.strategies.isolated.host import run_isolated
from app.strategies.isolated.native_host import run_native, NativeRun
from app.strategies.isolated.protocol import SandboxError
from app.strategies.models import PythonDraft
from app.strategies.optimization import (OptimizationResult, PythonOptimizationSpec,
                                         Trial, rank_trials, score_trial)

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


RESULT_ADAPTER = TypeAdapter(PythonOptimizationResult | OptimizationResult)


def optimize_python(inputs, definition: PythonDraft, spec: PythonOptimizationSpec, *,
                    broker_socket, cancelled=None, progress=None):
    if broker_socket is None:
        raise SandboxError("Python isolated runner broker unavailable")
    indices=spec.indices()
    if len(inputs.dataset.candles)*len(indices)>MAX_PYTHON_BAR_EVALUATIONS:
        raise ValueError("Python optimization exceeds candle-evaluation budget")
    deadline=monotonic()+MAX_PYTHON_SECONDS

    def check():
        if cancelled and cancelled():
            return True
        if monotonic()>=deadline:
            raise SandboxError("Python optimization time limit exceeded")
        return False

    trials=[]
    if progress:
        progress(0,len(indices))
    for index in indices:
        if check():
            raise BacktestCancelled()
        params=spec.parameters_at(index)
        remaining=max(.01,deadline-monotonic())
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
        else:
            moex=run.instrument.exchange==Exchange.MOEX
            with localcontext(Context(prec=28,rounding=ROUND_HALF_EVEN)):
                stats=report(run.trades,run.equity_history,inputs.account_config().balance,
                    252 if moex else 365,"Europe/Moscow" if moex else "UTC",
                    curve_stride=max(1,len(run.equity_history)))
        trials.append(score_trial(spec,index,spec.values_at(index),run.run_id,stats))
        if progress:
            progress(len(trials),len(indices))
    if check():
        raise BacktestCancelled()
    return PythonOptimizationResult(input_id=inputs.input_id,template=definition,spec=spec,
                                    trials=tuple(trials),ranking=rank_trials(spec,trials))
