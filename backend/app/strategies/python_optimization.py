"""Bounded independent trials with ordered durable checkpoint commits."""
from concurrent.futures import ThreadPoolExecutor, wait, FIRST_COMPLETED
from threading import Event
from decimal import Context, ROUND_HALF_EVEN, localcontext
import json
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
                                         Trial, HoldoutResult, WalkForwardResult, NativeOptimizationSummary, split_inputs, complete_holdout, rank_trials, score_trial, pareto_front,
                                         CandidateScenario, candidate_inputs, candidate_timeframe, has_scenario_axes, validate_scenario_plan)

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
    pareto_front: tuple[int, ...] = ()
    native_result: NativeOptimizationSummary | None = None
    holdout: HoldoutResult | None = None
    walk_forward_result: WalkForwardResult | None = None


RESULT_ADAPTER = TypeAdapter(PythonOptimizationResult | OptimizationResult)


class ResearchPaused(Exception):
    """Stop only between independent candidates; the saved prefix is complete."""


def research_identity(run):
    if isinstance(run, NativeRun):
        meta=run.native_report.metadata
        return {"format":1,"input_id":run.input_id,"execution":meta["execution_version"],
                "image_id":meta["image_id"],"engine_version":meta["engine_version"]}
    declared=run.strategy_spec
    if declared is None:
        raise ValueError("Missing optimization runner identity")
    image=json.loads(declared.parameters_json).get("image_id")
    if not image:
        raise ValueError("Missing optimization runner image identity")
    return {"format":1,"input_id":run.input_id,"execution":run.execution_version,
            "image_id":image,"engine_version":declared.version}


def optimize_python(inputs, definition: PythonDraft, spec: PythonOptimizationSpec, *,
                    broker_socket, cancelled=None, progress=None, deadline=None, holdout_observer=None,
                    checkpoint=None, resume_trials=(), resume_identity=None, elapsed_ms=0, pause_requested=None, worker_limit=None):
    if broker_socket is None:
        raise SandboxError("Python isolated runner broker unavailable")
    definition.validate_sweep(spec)
    validate_scenario_plan(spec,inputs.dataset.instrument,inputs.account_config(),native_engine=definition.engine=="backtesting")
    scenario_axes=has_scenario_axes(spec)
    dataset_id,base_input_id=inputs.identities() if scenario_axes else (None,None)
    resumable=checkpoint is not None
    if resumable and (spec.optimizer!="platform" or spec.walk_forward is not None or spec.holdout_start is not None):
        raise ValueError("Checkpoint supported only for independent platform trials")
    if not resumable and (resume_trials or resume_identity is not None or elapsed_ms or pause_requested is not None):
        raise ValueError("Missing optimization checkpoint callback")
    if spec.walk_forward is not None:
        from app.strategies.walk_forward import optimize_walk_forward
        return optimize_walk_forward(inputs,definition,spec,broker_socket=broker_socket,cancelled=cancelled,progress=progress)
    adaptive=spec.method=="tpe"
    indices=spec.indices() if not adaptive else None
    if (len(resume_trials)>spec.trial_count or len({t.index for t in resume_trials})!=len(resume_trials)
            or (not adaptive and tuple(t.index for t in resume_trials)!=indices[:len(resume_trials)])
            or any(t.values!=spec.values_at(t.index) for t in resume_trials)):
        raise ValueError("Saved candidates do not match optimization plan")
    if resume_trials and (resume_identity is None or resume_identity.get("input_id")!=(base_input_id if scenario_axes else inputs.input_id)
                          or resume_identity.get("format")!=1):
        raise ValueError("Frozen research checkpoint identity changed")
    if scenario_axes:
        for trial in resume_trials:
            candidate=candidate_inputs(inputs,spec,trial.index)
            if (trial.scenario is None or trial.scenario.input_id!=candidate.input_id_for_dataset(dataset_id)
                    or trial.scenario.config!=candidate.account_config()
                    or trial.scenario.signal_timeframe!=candidate_timeframe(definition.signal_timeframe,spec,trial.index)):
                raise ValueError("Saved candidate scenario mismatch")
    native=spec.optimizer=="native"
    if native and definition.engine!="backtesting":
        raise ValueError("Backtest.optimize requires a Backtesting.py project")
    evaluations=2*spec.trial_count+1 if native else spec.trial_count
    full=inputs
    validation=None
    if spec.holdout_start is not None:
        inputs,validation=split_inputs(full,spec.holdout_start)
    total=spec.trial_count+int(validation is not None)
    budget = spec.research_budget
    max_evaluations = budget.bar_evaluations if budget is not None else MAX_PYTHON_BAR_EVALUATIONS
    if len(inputs.dataset.candles)*evaluations+(len(validation.dataset.candles) if validation else 0)>max_evaluations:
        raise ValueError("Python optimization exceeds candle-evaluation budget")
    seconds = budget.time_limit_seconds if budget is not None else MAX_PYTHON_SECONDS
    started=monotonic()
    if deadline is None:
        deadline = started+seconds-elapsed_ms/1000 if seconds else float("inf")
    identity=resume_identity
    workers=min(spec.parallel_workers, worker_limit if worker_limit is not None else spec.parallel_workers)
    if adaptive and workers!=1:
        raise ValueError("Reproducible TPE requires one worker")
    if not 1 <= workers <= 8:
        raise ValueError("Invalid research worker limit")
    stop_workers=Event()

    def trial_seconds():
        # A long research budget never relaxes the individual sandbox deadline.
        return min(MAX_PYTHON_SECONDS, max(.01,deadline-monotonic()))

    def check():
        if stop_workers.is_set() or (cancelled and cancelled()):
            return True
        if monotonic()>=deadline:
            raise SandboxError("Python optimization time limit exceeded")
        return False

    def evaluate(inputs,index,observer=None):
        params=definition.candidate_parameters(spec,index)
        candidate=definition
        if scenario_axes:
            inputs=candidate_inputs(inputs,spec,index)
            candidate=definition.model_copy(update={"signal_timeframe":candidate_timeframe(definition.signal_timeframe,spec,index)})
        remaining=trial_seconds()
        # Fresh approved sandbox each time. Any unexpected user-code/transport
        # failure aborts the sweep; never disguise it as a valid zero-return trial.
        if definition.engine=="backtesting":
            run=run_native(inputs,candidate,broker_socket=broker_socket,parameters=params,
                           cancelled=check,total_seconds=remaining)
        else:
            run=run_isolated(inputs,candidate.source,broker_socket=broker_socket,
                profile_image=definition.environment_image,parameters=params,
                signal_timeframe=candidate.signal_timeframe,
                require_full_coverage=candidate.require_full_coverage,
                cancelled=check,total_seconds=remaining)
        current=research_identity(run) if resumable else None
        if scenario_axes:
            if run.input_id!=inputs.input_id_for_dataset(dataset_id):
                raise ValueError("Candidate input identity mismatch")
            if current is not None: current={**current,"input_id":base_input_id}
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
        trial=score_trial(spec,index,spec.values_at(index),run.run_id,stats)
        if scenario_axes:
            trial=trial.model_copy(update={"scenario":CandidateScenario(input_id=run.input_id,signal_timeframe=candidate.signal_timeframe,config=inputs.account_config())})
        return trial,current

    trials=list(resume_trials)
    if progress:
        progress(len(trials),total)
    native_result=None
    if native:
        if check():
            raise BacktestCancelled()
        native_result=NativeOptimizationSummary.model_validate(optimize_native(
            inputs,definition,spec,broker_socket=broker_socket,cancelled=check,
            total_seconds=trial_seconds()))
    def commit(result):
        nonlocal identity
        trial,current=result
        if cancelled and cancelled():
            raise BacktestCancelled()
        if resumable:
            if identity is not None and current!=identity:
                raise ValueError("Research runner or frozen input changed; cannot combine trials")
            identity=current
        paused=checkpoint(len(trials),trial,identity,elapsed_ms+int((monotonic()-started)*1000)) if checkpoint else False
        trials.append(trial)
        if progress:
            progress(len(trials),total)
        return paused

    def before_batch():
        if check():
            raise BacktestCancelled()
        if pause_requested and pause_requested():
            raise ResearchPaused()

    if adaptive:
        from app.strategies.tpe import TPEPlanner
        planner=TPEPlanner(spec)
        # Replay every completed ask/tell transition in order, including
        # rejected proposals. Pause/restart never re-executes saved trials.
        def replay_check():
            if cancelled and cancelled():
                raise BacktestCancelled()
            if pause_requested and pause_requested():
                raise ResearchPaused()
        planner.restore(resume_trials,replay_check)
        for _ in range(len(trials),spec.trial_count):
            before_batch()
            index=planner.ask(before_batch)
            trial,current=evaluate(inputs,index)
            paused=commit((planner.tell(trial),current))
            if paused or (pause_requested and pause_requested()):
                raise ResearchPaused()
    remaining_indices=indices[len(trials):] if indices is not None else ()
    if workers==1:
        for index in remaining_indices:
            before_batch()
            paused=commit(evaluate(inputs,index))
            if paused or (pause_requested and pause_requested()):
                raise ResearchPaused()
    else:
        # Fixed-size waves bound both sandbox count and buffered results.
        # Commit in candidate order regardless of completion order. Pause
        # drains the admitted wave, never schedules another wave.
        with ThreadPoolExecutor(max_workers=workers,thread_name_prefix="research") as pool:
            try:
                for start in range(0,len(remaining_indices),workers):
                    before_batch()
                    futures=[pool.submit(evaluate,inputs,index) for index in remaining_indices[start:start+workers]]
                    paused=False
                    position=0
                    pending=set(futures)
                    while position<len(futures):
                        done,pending=wait(pending,return_when=FIRST_COMPLETED)
                        # Persist any contiguous prefix; a later failure stops
                        # siblings promptly instead of waiting for an earlier slow trial.
                        while position<len(futures) and futures[position].done():
                            paused=commit(futures[position].result()) or paused
                            position+=1
                        for future in done:
                            if future.exception() is not None:
                                future.result()
                    if paused or (pause_requested and pause_requested()):
                        raise ResearchPaused()
            except BaseException:
                stop_workers.set()
                raise
    # If all trials were checkpointed, assembling the report consumes no new trial time.
    if (cancelled and cancelled()) or (not resumable and check()):
        raise BacktestCancelled()
    ranking=rank_trials(spec,trials)
    holdout=None
    if validation is not None:
        holdout=complete_holdout(full,validation,ranking,lambda segment,index:evaluate(segment,index,holdout_observer)[0],check)
        if progress: progress(total,total)
    return PythonOptimizationResult(input_id=inputs.input_id,template=definition,spec=spec,
                                    trials=tuple(trials),ranking=ranking,native_result=native_result,holdout=holdout,
                                    pareto_front=pareto_front(spec,trials))
