"""Concurrent independent trials, durable ordered commits, and bounded admission."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier, Event, Lock, Thread
from time import sleep
from unittest.mock import patch

import pytest
from pydantic import ValidationError

from app.backtest.runner import BacktestCancelled
from app.strategies.isolated.broker import serve
from app.strategies.isolated.broker_client import BrokerSandbox
from app.strategies.isolated.parallel import runner_slots
from app.strategies.isolated.protocol import SandboxError
from app.strategies.models import PythonDraft, OptimizationRequest
from app.strategies.optimization import PythonOptimizationSpec, PythonParameterAxis
from app.strategies.python_optimization import optimize_python, ResearchPaused
from app.strategies.service import StrategyService
from app.strategies.store import Conflict
from test_research_checkpoints import runner
from test_strategy_service import prepare, request


def plan(**kw):
    return PythonOptimizationSpec(kind="python",axes=(PythonParameterAxis(field="period",value_type="int",values=(5,9,13,17,21)),),min_trades=0,**kw)


def frozen():
    return asyncio.run(prepare(request("a"*32))),PythonDraft(kind="python",name="Code",source="pass",signal_timeframe="1m")


def test_parallel_validation_and_operator_limit(monkeypatch):
    for bad in (0,9,True,2.5):
        with pytest.raises(ValidationError):
            plan(parallel_workers=bad)
    with pytest.raises(ValidationError,match="Parallel trials"):
        plan(parallel_workers=2,optimizer="native")
    with pytest.raises(ValidationError,match="Parallel trials"):
        plan(parallel_workers=2,holdout_start="2025-12-01T12:00:00Z")
    monkeypatch.setenv("STRATEGY_MAX_PARALLEL","2")
    assert runner_slots()==2
    service=StrategyService(None,None)
    with pytest.raises(Conflict,match="operator limit"):
        asyncio.run(service.enqueue_optimization(OptimizationRequest(run=request("a"*32),spec=plan(parallel_workers=3))))
    for bad in ("0","9","2.5","foo"):
        monkeypatch.setenv("STRATEGY_MAX_PARALLEL",bad)
        with pytest.raises(ValueError):
            runner_slots()


def test_parallel_matches_sequential_and_pause_drains_wave():
    inputs,draft=frozen()
    spec=plan(parallel_workers=2)
    barrier=Barrier(2)
    lock=Lock()
    active=0
    peak=0
    finished=[]
    saved=[]
    def parallel_runner(inputs,source,**kwargs):
        nonlocal active,peak
        period=kwargs["parameters"]["period"]
        with lock:
            active+=1
            peak=max(peak,active)
        try:
            if period in (5,9):
                barrier.wait(timeout=3)
                if period==5:
                    sleep(.08)
            result=runner(inputs,source,**kwargs)
            with lock:
                finished.append(period)
            return result
        finally:
            with lock:
                active-=1
    with patch("app.strategies.python_optimization.run_isolated",side_effect=runner):
        sequential=optimize_python(inputs,draft,spec,broker_socket="/fake",worker_limit=1)
    with patch("app.strategies.python_optimization.run_isolated",side_effect=parallel_runner):
        with pytest.raises(ResearchPaused):
            optimize_python(inputs,draft,spec,broker_socket="/fake",
                checkpoint=lambda *args: saved.append(args) or True)
    assert peak==2 and active==0 and finished==[9,5]
    assert [row[1].index for row in saved]==[0,1]
    with patch("app.strategies.python_optimization.run_isolated",side_effect=runner) as mock:
        resumed=optimize_python(inputs,draft,spec,broker_socket="/fake",worker_limit=1,
            checkpoint=lambda *args:False,resume_trials=tuple(row[1] for row in saved),
            resume_identity=saved[-1][2],elapsed_ms=saved[-1][3])
        assert mock.call_count==3
    assert resumed==sequential


@pytest.mark.parametrize("failed_period",[5,9])
def test_parallel_failure_signals_other_workers_and_no_next_wave(failed_period):
    inputs,draft=frozen()
    barrier=Barrier(2)
    aborted=Event()
    seen=[]
    def fail(inputs,source,**kwargs):
        period=kwargs["parameters"]["period"]
        seen.append(period)
        barrier.wait(timeout=3)
        if period==failed_period:
            raise SandboxError("broken trial")
        for _ in range(300):
            if kwargs["cancelled"]():
                aborted.set()
                raise BacktestCancelled()
            sleep(.01)
        raise AssertionError("Sibling not cancelled")
    with patch("app.strategies.python_optimization.run_isolated",side_effect=fail):
        with pytest.raises(SandboxError,match="broken trial"):
            optimize_python(inputs,draft,plan(parallel_workers=2),broker_socket="/fake")
    assert aborted.is_set() and sorted(seen)==[5,9]


def test_broker_admission_and_shutdown(tmp_path):
    import socket
    try:
        with socket.socket(socket.AF_UNIX,socket.SOCK_STREAM):
            pass
    except PermissionError:
        pytest.skip("Unix sockets forbidden")
    path=tmp_path/"runner.sock"
    stopping,ready=Event(),Event()
    entered=Barrier(3)
    release=Event()
    lock=Lock()
    active=0
    maximum=0
    created=0
    def factory(image_id,**_):
        class Sandbox:
            def __enter__(self):
                nonlocal active,maximum,created
                self.image_id=image_id
                with lock:
                    active+=1
                    created+=1
                    maximum=max(maximum,active)
                    initial=created<=2
                if initial:
                    entered.wait(timeout=4)
                return self
            def __exit__(self,*_):
                nonlocal active
                with lock:
                    active-=1
        return Sandbox()
    thread=Thread(target=serve,args=(path,"sha256:"+"a"*64),kwargs={
        "stopping":stopping,"ready":ready,"sandbox_factory":factory,"max_workers":2},daemon=True)
    thread.start()
    def client():
        with BrokerSandbox(path):
            assert release.wait(5)
    try:
        assert ready.wait(3)
        with ThreadPoolExecutor(max_workers=3) as pool:
            try:
                first=[pool.submit(client) for _ in range(2)]
                entered.wait(timeout=4)
                third=pool.submit(client)
                sleep(.1)
                with lock:
                    assert active==2 and created==2
                release.set()
                for future in [*first,third]:
                    future.result(timeout=5)
            finally:
                release.set()
    finally:
        stopping.set()
        thread.join(5)
    assert not thread.is_alive() and not path.exists()
    assert active==0 and maximum==2 and created==3


def test_parallel_user_cancellation():
    inputs,draft=frozen()
    barrier=Barrier(2)
    cancelled=Event()
    closed=[]
    def run(inputs,source,**kwargs):
        period=kwargs["parameters"]["period"]
        barrier.wait(timeout=3)
        cancelled.set()
        try:
            assert kwargs["cancelled"]()
            raise BacktestCancelled()
        finally:
            closed.append(period)
    saved=[]
    with patch("app.strategies.python_optimization.run_isolated",side_effect=run):
        with pytest.raises(BacktestCancelled):
            optimize_python(inputs,draft,plan(parallel_workers=2),broker_socket="/fake",
                cancelled=cancelled.is_set,checkpoint=lambda *args:saved.append(args))
    assert sorted(closed)==[5,9] and not saved
