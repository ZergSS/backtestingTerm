"""One bounded local background worker; persistent queue and immutable artifacts."""
import asyncio
from decimal import Decimal
from collections.abc import Awaitable, Callable
import gzip
import json
import logging
from pathlib import Path
from threading import Event

from sqlalchemy.exc import SQLAlchemyError

from app.backtest.data import BacktestInput
from app.backtest.reporting import CSV_KINDS, _json_value, build_report, json_chunks, report_preview
from app.strategies.artifacts import pack_chunks, pack_csv, pack_input
from app.backtest.runner import BacktestCancelled
from app.strategies.models import PythonDraft, RunRequest, VisualDraft, ResearchOrigin
from app.strategies.isolated.host import run_isolated
from app.strategies.isolated.native_host import run_native, NativeRun, validate_native_scenario
from app.strategies.isolated.protocol import SandboxError
from app.strategies.isolated.parallel import runner_slots
from app.strategies.isolated.health import health_error
from app.strategies.isolated.environment_registry import read_registry, registry_path
from app.strategies.store import Conflict, NotFound, StrategyStore
from app.strategies.optimization import (CandidateScenario,OptimizationSpec, PythonOptimizationSpec,
                                         candidate_definition, optimize_visual, split_inputs, slice_input, Trial,
                                         candidate_config, candidate_inputs, candidate_timeframe, has_scenario_axes)
from app.strategies.python_optimization import RESULT_ADAPTER, optimize_python, ResearchPaused
from app.strategies.walk_forward import progress_total
from app.strategies.visual import VisualStrategyDefinition, run_visual

log=logging.getLogger(__name__)


def make_artifacts(result,event):
    if event.is_set(): raise BacktestCancelled()
    report=result.native_report if isinstance(result,NativeRun) else build_report(result)
    summary=json.loads(json.dumps({
        "metadata":report.metadata,"account":report.account,"execution":report.execution,
        "statistics":{k:v for k,v in report.statistics.items() if k!="curve"},
    },default=_json_value,allow_nan=False))
    payload=report.payload()
    full=pack_chunks(json_chunks(payload),event)
    exports={"preview":pack_chunks(json_chunks(report_preview(payload)),event)}
    for kind in (("trades","equity","statistics") if isinstance(result,NativeRun) else CSV_KINDS):
        if event.is_set(): raise BacktestCancelled()
        exports[kind]=pack_csv(report,kind,event)
    return summary,full,exports


def result_window(result, window):
    if result.walk_forward_result is None:
        if window is not None:
            raise Conflict("Not a Walk-Forward optimization")
        return result
    if window is None:
        raise Conflict("Walk-Forward requires a window index")
    selected=next((w for w in result.walk_forward_result.windows if w.index==window),None)
    if selected is None:
        raise NotFound("Walk-Forward window not found")
    return selected


class StrategyService:
    def __init__(self,store:StrategyStore,prepare:Callable[[RunRequest],Awaitable[BacktestInput]],capacity=4,*,broker_socket=None,manager_socket=None,broker_health=None):
        self.broker_socket=Path(broker_socket) if broker_socket else None
        self.manager_socket=Path(manager_socket) if manager_socket else None
        self.broker_health=Path(broker_health) if broker_health else None
        if self.broker_health is not None and not self.broker_health.is_absolute():
            raise ValueError("Strategy broker health path must be absolute")
        if self.manager_socket is not None and not self.manager_socket.is_absolute():
            raise ValueError("Strategy manager socket path must be absolute")
        if self.broker_socket is not None and not self.broker_socket.is_absolute():
            raise ValueError("Strategy broker socket path must be absolute")
        self.store,self.prepare,self.capacity=store,prepare,capacity
        self.parallel_limit=runner_slots()
        self.wake=asyncio.Event()
        self.stopping=False
        self.worker:asyncio.Task | None=None
        self.current_id=None
        self.cancel_event:Event | None=None
        self.pause_event:Event | None=None
        self.preparation:asyncio.Task | None=None
        self.processed=0

    def start(self):
        if self.worker is None:
            self.worker=asyncio.create_task(self._loop())

    async def stop(self):
        self.stopping=True
        if self.cancel_event: self.cancel_event.set()
        if self.preparation: self.preparation.cancel()
        self.wake.set()
        if self.worker:
            await self.worker
            self.worker=None

    def broker_health_error(self):
        return health_error(self.broker_health)

    def python_available(self):
        # Managed Compose checks fresh image readiness without consuming a busy slot.
        try:
            return self.broker_socket is not None and self.broker_socket.is_socket() and self.broker_health_error() is None
        except OSError:
            return False

    def environments(self):
        if self.broker_socket is None:
            return []
        try:
            return read_registry(registry_path(self.broker_socket))
        except (OSError,ValueError):
            log.warning("Python environment registry unavailable")
            return []

    async def enqueue(self,request):
        row=await self.store.enqueue(request,self.capacity,allow_python=self.python_available(),
            approved_images={p.image_id for p in self.environments()})
        self.wake.set()
        return row

    async def enqueue_optimization(self,request):
        if isinstance(request.spec,PythonOptimizationSpec) and request.spec.parallel_workers>self.parallel_limit:
            raise Conflict(f"Requested workers exceed operator limit ({self.parallel_limit})")
        row=await self.store.enqueue(request.run,self.capacity,optimization=request.spec,
            allow_python=self.python_available(),approved_images={p.image_id for p in self.environments()})
        self.wake.set()
        return row

    async def optimization_result(self,key):
        packed=await self.store.artifact(key,"report",job_kind="optimization")
        return await asyncio.to_thread(lambda: RESULT_ADAPTER.validate_json(gzip.decompress(packed)))

    async def enqueue_candidate(self,key,index,segment="training",window=None):
        source=await self.store.get_run(key,kind="optimization")
        report=await self.optimization_result(key)
        result=result_window(report,window)
        trial=next((trial for trial in result.trials if trial.index==index),None)
        if trial is None: raise NotFound("Candidate not found")
        payload=RunRequest.model_validate(source["request"])
        input_id=result.input_id
        if segment=="holdout":
            if not result.holdout or not result.holdout.trial or result.holdout.trial.index!=index:
                raise Conflict("Only the selected training winner has a holdout result")
            trial=result.holdout.trial
            input_id=result.holdout.input_id
            payload=RunRequest.model_validate({**payload.model_dump(),
                "warmup_start":result.holdout.warmup_start,"start":result.holdout.start,"end":result.holdout.end})
        elif segment=="training":
            if result.holdout:
                payload=RunRequest.model_validate({**payload.model_dump(),
                    "warmup_start":result.training_warmup_start if window is not None else payload.warmup_start,
                    "start":result.holdout.training_start,"end":result.holdout.start})
        else:
            raise Conflict("Unknown optimization segment")
        if trial.run_id is None: raise Conflict("Invalid candidate cannot be backtested")
        if has_scenario_axes(report.spec):
            if trial.scenario is None or trial.scenario.config!=candidate_config(payload.config,report.spec,index):
                raise Conflict("Candidate scenario snapshot mismatch")
            origin=payload.specification_origin
            if origin is not None and any(getattr(trial.scenario.config,k)!=v for k,v in origin.fields.items()):
                origin=origin.model_copy(update={"mode":"manual_override"})
            payload=RunRequest.model_validate({**payload.model_dump(),"config":trial.scenario.config,"specification_origin":origin})
            input_id=trial.scenario.input_id
        selection={"optimization_id":key,"candidate_index":index,
                   "expected_run_id":trial.run_id,"input_id":input_id}
        if result.holdout:
            selection["segment"]=segment
        if window is not None:
            selection["window"]=window
        row=await self.store.enqueue(payload,self.capacity,
                                     selection=selection,allow_python=self.python_available(),
                                     approved_images={p.image_id for p in self.environments()})
        self.wake.set()
        return row

    async def save_candidate(self,key,index,expected_revision,window=None,source_revision=None):
        source=await self.store.get_run(key,kind="optimization")
        original_revision=source["revision"]
        if (source_revision is None and original_revision!=expected_revision) or (source_revision is not None and source_revision!=original_revision):
            raise Conflict("Explicitly select the source revision and current latest revision")
        if expected_revision<original_revision:
            raise Conflict("Latest revision cannot precede source revision")
        report=await self.optimization_result(key)
        result=result_window(report,window)
        trial=next((t for t in result.trials if t.index==index),None)
        if trial is None:
            raise NotFound("Candidate not found")
        if trial.run_id is None or trial.status=="invalid":
            raise Conflict("Invalid candidate cannot be saved")
        original=await self.store.get(source["strategy_id"],original_revision)
        if has_scenario_axes(report.spec) and trial.scenario is None:
            raise Conflict("Candidate scenario missing")
        scenario=trial.scenario or CandidateScenario(input_id=result.input_id,
            signal_timeframe=candidate_timeframe(report.template.signal_timeframe,report.spec,index),
            config=RunRequest.model_validate(source["request"]).config)
        origin=ResearchOrigin(optimization_id=key,candidate_index=index,scenario=scenario,window=window,
                              source_revision=original_revision)
        if isinstance(report.template,PythonDraft):
            definition=PythonDraft.model_validate(original["draft"])
            if report.template!=definition:
                raise Conflict("Optimization snapshot mismatch")
            draft=PythonDraft.model_validate({**definition.model_dump(),
                "parameters":definition.candidate_saved_parameters(report.spec,index),
                "signal_timeframe":candidate_timeframe(definition.signal_timeframe,report.spec,index),
                "research_origin":origin})
        else:
            definition=VisualDraft.model_validate(original["draft"]).definition
            if report.template!=definition:
                raise Conflict("Optimization snapshot mismatch")
            draft=VisualDraft(kind="visual",definition=candidate_definition(definition,report.spec,index),research_origin=origin)
        return await self.store.revise(source["strategy_id"],expected_revision,draft)

    async def cancel(self,key,*,kind="backtest"):
        row=await self.store.request_cancel(key,kind=kind)
        if key==self.current_id and self.cancel_event:
            self.cancel_event.set()
            if self.preparation: self.preparation.cancel()
        self.wake.set()
        return row

    async def pause(self,key):
        row=await self.store.request_pause(key)
        if key==self.current_id and self.pause_event:
            self.pause_event.set()
        self.wake.set()
        return row

    async def resume(self,key):
        if not self.python_available():
            raise Conflict(self.broker_health_error() or "Python isolated runner broker unavailable; resume after it is ready")
        row=await self.store.resume(key,self.capacity)
        self.wake.set()
        return row

    async def _wait(self,timeout=1.0):
        try: await asyncio.wait_for(self.wake.wait(),timeout)
        except TimeoutError: pass
        self.wake.clear()

    async def _loop(self):
        recovered=False
        while not self.stopping:
            try:
                if not recovered:
                    await self.store.recover()
                    recovered=True
                row=await self.store.claim()
                if row:
                    await self._execute(row)
                    continue
            except (SQLAlchemyError,OSError) as exc:
                # The terminal may start without a migrated database in CLI/tests.
                # No credentials or raw SQL errors are returned to clients.
                log.debug("Strategy worker database unavailable: %s",type(exc).__name__)
                # Reconcile a possibly interrupted claimed row after connectivity returns.
                recovered=False
                await self._wait(3)
                continue
            await self._wait()

    async def _require_transition(self,key,ok,event):
        if ok: return
        row=await self.store.get_run(key,kind=None)
        if event.is_set() or row["cancel_requested"]:
            raise BacktestCancelled()
        if row["resumable"] and row["pause_requested"]:
            raise ResearchPaused()
        raise RuntimeError("Unexpected backtest job state")

    async def _execute(self,row):
        key=row["id"]
        self.current_id=key
        event=self.cancel_event=Event()
        pause=self.pause_event=Event()
        resumable=row["resumable"]
        state=None
        previous_trials=()
        self.processed=0
        try:
            if self.stopping: raise BacktestCancelled()
            # A cancellation may have landed between claim and setting current_id.
            if (await self.store.get_run(key,kind=None))["cancel_requested"]: raise BacktestCancelled()
            request=RunRequest.model_validate(row["request"])
            optimization=row["job_kind"]=="optimization"
            selection=row["selection"]
            python=row["draft"]["kind"]=="python"
            spec=(PythonOptimizationSpec if python else OptimizationSpec).model_validate(row["optimization_spec"]) if optimization else None
            parameters=None
            if python:
                if not self.python_available():
                    raise SandboxError(self.broker_health_error() or "Python isolated runner broker unavailable")
                definition=PythonDraft.model_validate(row["draft"])
                parameters=definition.python_parameters() or None
                if definition.environment_image:
                    profile=next((p for p in self.environments() if p.image_id==definition.environment_image),None)
                    if profile is None or profile.project_sha!=definition.project_snapshot or profile.project_module!=definition.project_module or profile.project_class!=definition.project_class or profile.engine!=definition.engine:
                        raise SandboxError("Python environment not approved or project snapshot mismatch")
                if definition.engine=="backtesting":
                    validate_native_scenario(request.instrument,request.config)
                if definition.signal_timeframe.value=="30s":
                    raise ValueError("30s signals require 30s base history")
            else:
                definition=VisualStrategyDefinition.model_validate(row["draft"]["definition"])
            if resumable:
                state,previous_trials=await self.store.checkpoint_state(key)
                previous_trials=tuple(Trial.model_validate(t) for t in previous_trials)
                self.processed=len(previous_trials)
            if resumable and state["input_gzip"] is not None:
                # The input was already committed before the first candidate. Never refetch on resume.
                snapshot=state["input_gzip"]
                inputs=await asyncio.to_thread(lambda: BacktestInput.model_validate_json(gzip.decompress(snapshot)))
            elif selection:
                # Replay the exact frozen dataset and candidate from the completed
                # optimization; never fetch market history again.
                source_key=selection["optimization_id"]
                source=await self.optimization_result(source_key)
                segment=selection.get("segment","training")
                window=selection.get("window")
                context=result_window(source,window)
                expected=context.holdout.trial if segment=="holdout" and context.holdout else next(
                    (t for t in context.trials if t.index==selection["candidate_index"]),None)
                expected_input=context.holdout.input_id if segment=="holdout" and context.holdout else context.input_id
                scenario_axes=has_scenario_axes(source.spec)
                if scenario_axes:
                    if expected is None or expected.scenario is None:
                        raise ValueError("Missing candidate scenario")
                    expected_input=expected.scenario.input_id
                if (source.template!=definition or expected_input!=selection["input_id"] or
                    expected is None or expected.index!=selection["candidate_index"] or expected.run_id!=selection["expected_run_id"]):
                    raise ValueError("Optimization snapshot mismatch")
                if python:
                    parameters=definition.candidate_parameters(source.spec,selection["candidate_index"])
                    if scenario_axes:
                        definition=definition.model_copy(update={"signal_timeframe":candidate_timeframe(definition.signal_timeframe,source.spec,selection["candidate_index"])})
                else:
                    definition=candidate_definition(source.template,source.spec,selection["candidate_index"])
                snapshot=await self.store.artifact(source_key,"input",job_kind="optimization")
                inputs=await asyncio.to_thread(
                    lambda: BacktestInput.model_validate_json(gzip.decompress(snapshot)))
                def frozen_candidate():
                    original=inputs
                    if context.holdout:
                        if window is not None:
                            if original.input_id!=source.input_id:
                                raise ValueError("Walk-Forward full history identity changed")
                            original=slice_input(original,context.training_warmup_start,
                                                 context.holdout.training_start,context.holdout.end)
                        if original.input_id!=context.holdout.full_input_id:
                            raise ValueError("Optimization window history identity changed")
                        training,holdout=split_inputs(original,context.holdout.start)
                        subset=holdout if segment=="holdout" else training
                        base_expected=context.holdout.input_id if segment=="holdout" else context.input_id
                        if subset.input_id!=base_expected:
                            raise ValueError("Optimization segment identity changed")
                        original=subset
                    elif original.input_id!=source.input_id:
                        raise ValueError("Frozen optimization base identity changed")
                    if scenario_axes:
                        original=candidate_inputs(original,source.spec,selection["candidate_index"])
                        if (original.account_config()!=expected.scenario.config
                            or original.account_config()!=request.config or definition.signal_timeframe!=expected.scenario.signal_timeframe):
                            raise ValueError("Candidate scenario snapshot mismatch")
                    if original.input_id!=expected_input:
                        raise ValueError("Candidate input identity changed")
                    return original,pack_input(original,event)
                if scenario_axes or context.holdout:
                    inputs,snapshot=await asyncio.to_thread(frozen_candidate)
            else:
                self.preparation=asyncio.create_task(self.prepare(request))
                try:
                    inputs=await self.preparation
                except asyncio.CancelledError:
                    if event.is_set() or self.stopping: raise BacktestCancelled() from None
                    raise
                finally:
                    self.preparation=None
                if event.is_set(): raise BacktestCancelled()
                snapshot=await asyncio.to_thread(pack_input,inputs,event)
            if event.is_set(): raise BacktestCancelled()
            total=progress_total(spec,inputs.dataset.start,inputs.dataset.end) if optimization else sum(1 for _ in inputs.dataset.trading_candles())
            await self._require_transition(key,await self.store.transition(
                key,"preparing","running",input_gzip=snapshot,total_bars=total),event)
            del snapshot
            if state is not None:
                # Avoid retaining the compressed input for the entire sweep.
                state.pop("input_gzip",None)
            if resumable and (pause.is_set() or (await self.store.get_run(key,kind=None))["pause_requested"]):
                raise ResearchPaused()
            def progress(n): self.processed=n
            if optimization:
                if python:
                    options={}
                    if resumable:
                        loop=asyncio.get_running_loop()
                        def persist(ordinal,trial,identity,elapsed_ms):
                            # Wait for the short DB transaction before starting another sandbox.
                            return asyncio.run_coroutine_threadsafe(
                                self.store.save_trial(key,ordinal,trial,identity,elapsed_ms),loop).result()
                        options=dict(checkpoint=persist,resume_trials=previous_trials,
                            resume_identity=state["checkpoint_identity"],elapsed_ms=state["research_elapsed_ms"],
                            pause_requested=pause.is_set)
                    work=asyncio.to_thread(optimize_python,inputs,definition,spec,broker_socket=self.broker_socket,
                                           cancelled=event.is_set,progress=lambda n,_:progress(n),worker_limit=self.parallel_limit,**options)
                else:
                    work=asyncio.to_thread(optimize_visual,inputs,definition,spec,
                                           cancelled=event.is_set,progress=lambda n,_:progress(n))
            elif python:
                # The only Python execution path from HTTP is the configured Unix broker.
                # Never call the local Docker CLI or trust a client-supplied path.
                if self.broker_socket is None:
                    raise SandboxError("Python isolated runner broker unavailable")
                if definition.engine=="backtesting":
                    work=asyncio.to_thread(run_native,inputs,definition,broker_socket=self.broker_socket,
                                           cancelled=event.is_set,progress=progress,parameters=parameters)
                else:
                    work=asyncio.to_thread(run_isolated,inputs,definition.source,
                        signal_timeframe=definition.signal_timeframe,
                        require_full_coverage=definition.require_full_coverage,
                        broker_socket=self.broker_socket,profile_image=definition.environment_image,
                        cancelled=event.is_set,progress=progress,parameters=parameters)
            else:
                work=asyncio.to_thread(run_visual,inputs,definition,
                    cancelled=event.is_set,progress=progress)
            task=asyncio.create_task(work)
            # Wait for the trusted CPU task even if progress persistence fails.
            try:
                saved=0
                while not task.done():
                    await asyncio.wait({task},timeout=.25)
                    if not resumable and self.processed!=saved:
                        await self.store.progress(key,self.processed)
                        saved=self.processed
                    # Also honor cancellation persisted by another API process.
                    current=await self.store.get_run(key,kind=None)
                    if current["cancel_requested"]:
                        event.set()
                    if resumable and current["pause_requested"]:
                        pause.set()
                result=task.result()
                del inputs
            except BaseException:
                event.set()
                await asyncio.gather(task,return_exceptions=True)
                raise
            if event.is_set(): raise BacktestCancelled()
            if selection and (result.input_id!=selection["input_id"] or
                              result.run_id!=selection["expected_run_id"]):
                raise ValueError("Candidate run identity changed; repeat optimization")
            processed=total if optimization and result.walk_forward_result is not None else (len(result.trials)+int(result.holdout is not None) if optimization else result.processed_bars)
            await self._require_transition(key,await self.store.transition(
                key,"running","reporting",processed_bars=processed),event)
            if optimization:
                best=next((t for t in result.trials if result.ranking and t.index==result.ranking[0]),None)
                summary={"input_id":result.input_id,"objective":result.spec.objective,
                         "trial_count":len(result.trials),"ranked_count":len(result.ranking),
                         "invalid_count":sum(t.status=="invalid" for t in result.trials),
                         "best":best.model_dump(mode="json") if best else None,
                         "pareto_count":len(result.pareto_front)}
                if result.holdout is not None:
                    summary["holdout"]=result.holdout.model_dump(mode="json")
                if result.walk_forward_result is not None:
                    wf=result.walk_forward_result
                    summary.update(trial_count=sum(len(w.trials) for w in wf.windows),
                        ranked_count=sum(len(w.ranking) for w in wf.windows),
                        invalid_count=sum(t.status=="invalid" for w in wf.windows for t in w.trials),
                        walk_forward={"window_count":len(wf.windows),"evaluated_windows":wf.evaluated_windows,
                                      "skipped_windows":wf.skipped_windows,"unused_tail_minutes":wf.unused_tail_minutes})
                    if wf.analytics is not None:
                        summary["walk_forward"]["analytics"]=wf.analytics.model_dump(mode="json",
                            exclude={"curve","parameters","combinations"})


                report=await asyncio.to_thread(
                    lambda: pack_chunks((result.model_dump_json().encode(),),event))
                exports={}
            else:
                summary,report,exports=await asyncio.to_thread(make_artifacts,result,event)
                if selection:
                    stats=summary["statistics"]
                    metrics={key:stats[key] for key in ("return_pct","max_drawdown_pct","sharpe_ratio","final_equity")}
                    metrics.update({key:stats["overall"][key] for key in ("profit_factor","net_profit","trade_count")})
                    for metric,value in metrics.items():
                        actual=None if value is None else Decimal(str(value))
                        if actual!=getattr(expected,metric):
                            raise ValueError(f"Candidate result differs for {metric}; strategy may be nondeterministic; repeat optimization")
            if event.is_set(): raise BacktestCancelled()
            await self._require_transition(key,await self.store.complete(
                key,summary,report,exports,processed),event)
        except ResearchPaused:
            await self.store.finish_paused(key)
        except BacktestCancelled:
            if resumable and self.stopping:
                # finish_paused gives explicit user cancellation precedence.
                await self.store.finish_paused(key)
            else:
                await self.store.finish_error(key,"Cancelled",cancelled=True)
        except (SQLAlchemyError,OSError):
            raise
        except Exception as exc:
            # Expected validation/provider messages are useful. Unexpected internals
            # are logged server-side rather than leaking URLs, filesystem or secrets.
            from app.providers.base import ProviderError
            if isinstance(exc,(ValueError,ProviderError,SandboxError)):
                message=str(exc)
            else:
                log.exception("Strategy run %s failed",key)
                message="Internal backtest error; see backend logs"
            await self.store.finish_error(key,message)
        finally:
            self.preparation=None
            self.cancel_event=None
            self.pause_event=None
            self.current_id=None
