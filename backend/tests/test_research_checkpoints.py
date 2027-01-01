"""Checkpoint API and restart recovery on a portable transactional database."""
import asyncio
from pathlib import Path
from threading import Event
from unittest.mock import patch

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy.ext.asyncio import create_async_engine

from app.backtest.data import StrategySpec
from app.strategies.artifacts import pack_input
from app.strategies.http import router
from app.strategies.models import PythonDraft, OptimizationRequest
from app.strategies.optimization import PythonOptimizationSpec, PythonParameterAxis
from app.strategies.python_optimization import optimize_python, ResearchPaused
from app.strategies.sdk import SignalStrategy, run_strategy
from app.strategies.service import StrategyService
from app.strategies.store import StrategyStore, metadata, Conflict
from test_strategy_service import prepare, request, await_status


def spec():
    return PythonOptimizationSpec(kind="python",axes=(PythonParameterAxis(field="period",value_type="int",values=(5,9,13)),),
                                  min_trades=0,method="random",seed=7)


def runner(inputs,source,image="a",**kwargs):
    return run_strategy(inputs,SignalStrategy,signal_timeframe=kwargs["signal_timeframe"],
        strategy_spec=StrategySpec.from_parameters("isolated-python","1",
            {"image_id":"sha256:"+image*64,"parameters":kwargs["parameters"]}),cancelled=kwargs["cancelled"])


def test_checkpoint_prefix_identity_and_deadline():
    async def frozen():
        return await prepare(request("a"*32))
    inputs=asyncio.run(frozen())
    draft=PythonDraft(kind="python",name="Code",source="pass",signal_timeframe="1m")
    plan=spec()
    saved=[]
    def checkpoint(ordinal,trial,identity,elapsed):
        saved.append((ordinal,trial,identity,elapsed))
        return True
    with patch("app.strategies.python_optimization.run_isolated",side_effect=runner):
        expected=optimize_python(inputs,draft,plan,broker_socket="/broker")
        with pytest.raises(ResearchPaused):
            optimize_python(inputs,draft,plan,broker_socket="/broker",checkpoint=checkpoint)
        first=saved[0]
        result=optimize_python(inputs,draft,plan,broker_socket="/broker",
            checkpoint=lambda *args:False,resume_trials=(first[1],),resume_identity=first[2],elapsed_ms=first[3])
        assert result==expected
        with pytest.raises(ValueError,match="Saved candidates"):
            optimize_python(inputs,draft,plan,broker_socket="/broker",checkpoint=checkpoint,
                resume_trials=(expected.trials[1],),resume_identity=first[2])
    with patch("app.strategies.python_optimization.run_isolated",side_effect=lambda *a,**kw:runner(*a,image="b",**kw)):
        with pytest.raises(ValueError,match="runner or frozen input changed"):
            optimize_python(inputs,draft,plan,broker_socket="/broker",checkpoint=checkpoint,
                resume_trials=(first[1],),resume_identity=first[2])


@pytest.mark.parametrize("workers",[1,2])
def test_pausing_api_resume_and_frozen_input(tmp_path,monkeypatch,workers):
    monkeypatch.setenv("STRATEGY_MAX_PARALLEL",str(workers))
    async def exercise():
        engine=create_async_engine("sqlite+aiosqlite:///"+str(tmp_path/"checkpoint.db"))
        async with engine.begin() as conn:
            await conn.run_sync(metadata.create_all)
        store=StrategyStore(engine)
        service=StrategyService(store,prepare,broker_socket=Path("/fake"))
        service.python_available=lambda:True
        app=FastAPI();app.state.strategy_service=service;app.include_router(router)
        draft=PythonDraft(kind="python",name="Code",source="pass",signal_timeframe="1m")
        row=await store.create(draft)
        plan=spec().model_copy(update={"parallel_workers":workers})
        body=OptimizationRequest(run=request(row["id"]),spec=plan)
        began=asyncio.Event(); release=Event(); calls=[]; loop=asyncio.get_running_loop()
        def slow(inputs,source,**kwargs):
            calls.append(kwargs["parameters"])
            if kwargs["parameters"]==plan.parameters_at(plan.indices()[0]):
                loop.call_soon_threadsafe(began.set)
                assert release.wait(5)
            return runner(inputs,source,**kwargs)
        try:
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url="http://test") as client:
                created=await client.post("/api/optimizations",json=body.model_dump(mode="json"))
                assert created.status_code==202 and created.json()["resumable"]
                key=created.json()["id"]
                with patch("app.strategies.python_optimization.run_isolated",side_effect=slow):
                    service.start()
                    await asyncio.wait_for(began.wait(),3)
                    paused=await client.post(f"/api/optimizations/{key}/pause")
                    assert paused.status_code==200 and paused.json()["pause_requested"]
                    release.set()
                    job=await await_status(store,key,("paused","failed"),kind="optimization")
                    assert job["status"]=="paused" and job["processed_bars"]==workers,job
                    saved=await client.get(f"/api/optimizations/{key}/checkpoint")
                    assert saved.status_code==200 and len(saved.json())==workers
                    assert (await client.get(f"/api/optimizations/{key}/report")).status_code==409
                    await service.stop()
                    # A different worker and unavailable provider cannot change the frozen input.
                    async def no_prepare(_):
                        raise AssertionError("Resume must use stored input")
                    monkeypatch.setenv("STRATEGY_MAX_PARALLEL","1")
                    service=StrategyService(store,no_prepare,broker_socket=Path("/fake"))
                    service.python_available=lambda:True
                    app.state.strategy_service=service
                    resumed=await client.post(f"/api/optimizations/{key}/resume")
                    assert resumed.status_code==200
                    service.start()
                    job=await await_status(store,key,kind="optimization")
                    assert job["status"]=="completed",job
                    report=await service.optimization_result(key)
                    assert len(calls)==3
                    assert len(set(t.index for t in report.trials))==3
                    assert report.trials[0].model_dump(mode="json")==saved.json()[-1]
                    assert report.input_id==(await prepare(body.run)).input_id
                    assert (await client.get(f"/api/optimizations/{key}/checkpoint?limit=1&offset=2")).json()==[saved.json()[-1]]
        finally:
            release.set()
            await service.stop()
            await engine.dispose()
    asyncio.run(exercise())


def test_recover_interrupted_checkpoint_and_cancel_paused(tmp_path):
    async def exercise():
        engine=create_async_engine("sqlite+aiosqlite:///"+str(tmp_path/"recovery.db"))
        async with engine.begin() as conn:
            await conn.run_sync(metadata.create_all)
        store=StrategyStore(engine)
        draft=PythonDraft(kind="python",name="Code",source="pass",signal_timeframe="1m")
        row=await store.create(draft)
        req=request(row["id"])
        job=await store.enqueue(req,optimization=spec(),allow_python=True)
        assert (await store.claim())["id"]==job["id"]
        inputs=await prepare(req)
        assert await store.transition(job["id"],"preparing","running",
                                      input_gzip=pack_input(inputs,Event()),total_bars=3)
        seen=[]
        with patch("app.strategies.python_optimization.run_isolated",side_effect=runner):
            with pytest.raises(ResearchPaused):
                optimize_python(inputs,draft,spec(),broker_socket="/fake",
                    checkpoint=lambda *args:seen.append(args) or True)
        await store.save_trial(job["id"],*seen[0])
        await store.recover()
        state, trials=await store.checkpoint_state(job["id"])
        assert len(trials)==1 and state["input_gzip"] is not None
        assert (await store.get_run(job["id"],kind="optimization"))["status"]=="paused"
        await store.archive(row["id"])
        with pytest.raises(Conflict,match="active"):
            await store.purge(row["id"])
        await store.request_cancel(job["id"],kind="optimization")
        assert (await store.get_run(job["id"],kind="optimization"))["status"]=="cancelled"
        assert len(await store.recent_trials(job["id"]))==1
        await store.purge(row["id"])
        await engine.dispose()
    asyncio.run(exercise())
