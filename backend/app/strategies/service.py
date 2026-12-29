"""One bounded local background worker; persistent queue and immutable artifacts."""
import asyncio
from collections.abc import Awaitable, Callable
import json
import logging
from pathlib import Path
from threading import Event

from sqlalchemy.exc import SQLAlchemyError

from app.backtest.data import BacktestInput
from app.backtest.reporting import CSV_KINDS, _json_value, build_report, json_chunks, report_preview
from app.strategies.artifacts import pack_chunks, pack_csv, pack_input
from app.backtest.runner import BacktestCancelled
from app.strategies.models import PythonDraft, RunRequest
from app.strategies.isolated.host import run_isolated
from app.strategies.isolated.native_host import run_native, NativeRun, validate_native_scenario
from app.strategies.isolated.protocol import SandboxError
from app.strategies.isolated.environment_registry import read_registry, registry_path
from app.strategies.store import StrategyStore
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


class StrategyService:
    def __init__(self,store:StrategyStore,prepare:Callable[[RunRequest],Awaitable[BacktestInput]],capacity=4,*,broker_socket=None,manager_socket=None):
        self.broker_socket=Path(broker_socket) if broker_socket else None
        self.manager_socket=Path(manager_socket) if manager_socket else None
        if self.manager_socket is not None and not self.manager_socket.is_absolute():
            raise ValueError("Strategy manager socket path must be absolute")
        if self.broker_socket is not None and not self.broker_socket.is_absolute():
            raise ValueError("Strategy broker socket path must be absolute")
        self.store,self.prepare,self.capacity=store,prepare,capacity
        self.wake=asyncio.Event()
        self.stopping=False
        self.worker:asyncio.Task | None=None
        self.current_id=None
        self.cancel_event:Event | None=None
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

    def python_available(self):
        # Existence is only an availability hint, never a successful handshake.
        try:
            return self.broker_socket is not None and self.broker_socket.is_socket()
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

    async def cancel(self,key):
        row=await self.store.request_cancel(key)
        if key==self.current_id and self.cancel_event:
            self.cancel_event.set()
            if self.preparation: self.preparation.cancel()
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
        if event.is_set() or (await self.store.get_run(key))["cancel_requested"]:
            raise BacktestCancelled()
        raise RuntimeError("Unexpected backtest job state")

    async def _execute(self,row):
        key=row["id"]
        self.current_id=key
        event=self.cancel_event=Event()
        self.processed=0
        try:
            if self.stopping: raise BacktestCancelled()
            # A cancellation may have landed between claim and setting current_id.
            if (await self.store.get_run(key))["cancel_requested"]: raise BacktestCancelled()
            request=RunRequest.model_validate(row["request"])
            python=row["draft"]["kind"]=="python"
            if python:
                if not self.python_available():
                    raise SandboxError("Python isolated runner broker unavailable")
                definition=PythonDraft.model_validate(row["draft"])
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
            total=sum(1 for _ in inputs.dataset.trading_candles())
            await self._require_transition(key,await self.store.transition(
                key,"preparing","running",input_gzip=snapshot,total_bars=total),event)
            del snapshot
            def progress(n): self.processed=n
            if python:
                # The only Python execution path from HTTP is the configured Unix broker.
                # Never call the local Docker CLI or trust a client-supplied path.
                if self.broker_socket is None:
                    raise SandboxError("Python isolated runner broker unavailable")
                if definition.engine=="backtesting":
                    work=asyncio.to_thread(run_native,inputs,definition,broker_socket=self.broker_socket,
                                           cancelled=event.is_set,progress=progress)
                else:
                    work=asyncio.to_thread(run_isolated,inputs,definition.source,
                        signal_timeframe=definition.signal_timeframe,
                        require_full_coverage=definition.require_full_coverage,
                        broker_socket=self.broker_socket,profile_image=definition.environment_image,
                        cancelled=event.is_set,progress=progress)
            else:
                work=asyncio.to_thread(run_visual,inputs,definition,
                    cancelled=event.is_set,progress=progress)
            task=asyncio.create_task(work)
            # Wait for the trusted CPU task even if progress persistence fails.
            try:
                saved=0
                while not task.done():
                    await asyncio.wait({task},timeout=.25)
                    if self.processed!=saved:
                        await self.store.progress(key,self.processed)
                        saved=self.processed
                result=task.result()
                del inputs
            except BaseException:
                event.set()
                await asyncio.gather(task,return_exceptions=True)
                raise
            if event.is_set(): raise BacktestCancelled()
            await self._require_transition(key,await self.store.transition(
                key,"running","reporting",processed_bars=result.processed_bars),event)
            summary,report,exports=await asyncio.to_thread(make_artifacts,result,event)
            if event.is_set(): raise BacktestCancelled()
            await self._require_transition(key,await self.store.complete(
                key,summary,report,exports,result.processed_bars),event)
        except BacktestCancelled:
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
            self.current_id=None
