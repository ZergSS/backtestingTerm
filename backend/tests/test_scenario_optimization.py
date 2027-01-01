"""Typed axes and exact candidate scenarios for both strategy engines."""
import asyncio
from unittest.mock import patch
from decimal import Decimal

import httpx
import pytest
from fastapi import FastAPI
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import create_async_engine

from app.strategies.http import router
from app.strategies.models import PythonDraft, OptimizationRequest
from app.strategies.optimization import (OptimizationSpec, ParameterAxis, PythonOptimizationSpec,
    PythonParameterAxis, TPEConfig, candidate_config, validate_scenario_plan)
from app.strategies.python_optimization import optimize_python, ResearchPaused
from app.strategies.service import StrategyService
from app.strategies.store import StrategyStore, metadata
from app.backtest.data import StrategySpec
from app.strategies.sdk import run_strategy, SignalStrategy
from test_strategy_service import prepare, request, visual, await_status


def python_axis(field,values,value_type="int",scope="scenario"):
    return PythonParameterAxis(field=field,scope=scope,values=values,value_type=value_type)


def fake_runner(inputs,source,**kwargs):
    return run_strategy(inputs,SignalStrategy,signal_timeframe=kwargs["signal_timeframe"],
        strategy_spec=StrategySpec.from_parameters("isolated-python","1",
            {"image_id":"sha256:"+"a"*64,"parameters":kwargs["parameters"]}),
        cancelled=kwargs["cancelled"])


def test_typed_axes_validation():
    for field,values,kind in [("signal_timeframe",(2,),"int"),("signal_timeframe",(5,),"float"),
                             ("max_leverage",(0,),"int"),("fee_rate",("0.02",),"float"),
                             ("slippage_bps",(101,),"float"),("price_step",(1,),"int")]:
        with pytest.raises(ValidationError):
            python_axis(field,values,kind)
    for kwargs in ({"optimizer":"native"},{"holdout_start":"2025-12-01T00:02:00Z"},
                   {"walk_forward":{"train_minutes":1,"test_minutes":1}}):
        with pytest.raises(ValidationError):
            PythonOptimizationSpec(kind="python",axes=(python_axis("signal_timeframe",(1,5)),),**kwargs)
    # A legitimate Python kwarg with the same spelling is not an account override.
    spec=PythonOptimizationSpec(kind="python",axes=(python_axis("max_leverage",(2,),scope="strategy"),
        python_axis("max_leverage",(5,))),min_trades=0)
    assert spec.parameters_at(0)=={"max_leverage":2}
    assert candidate_config(request("a"*32).config,spec,0).max_leverage==5
    with pytest.raises(ValueError,match="Backtesting.py"):
        validate_scenario_plan(spec,request("a"*32).instrument,request("a"*32).config,native_engine=True)


@pytest.mark.parametrize("kind",["visual","python"])
@pytest.mark.parametrize("adaptive",[False,True])
def test_scenario_api_roundtrip(tmp_path,monkeypatch,kind,adaptive):
    monkeypatch.setenv("STRATEGY_MAX_PARALLEL","2")
    async def exercise():
        engine=create_async_engine("sqlite+aiosqlite:///"+str(tmp_path/"scenarios.db"))
        async with engine.begin() as conn:
            await conn.run_sync(metadata.create_all)
        store=StrategyStore(engine)
        calls=[]
        async def counted(body):
            calls.append(body)
            return await prepare(body)
        service=StrategyService(store,counted,broker_socket="/fake")
        service.python_available=lambda:True
        app=FastAPI();app.state.strategy_service=service;app.include_router(router)
        if kind=="python":
            draft=PythonDraft(kind="python",name="Code",source="pass",signal_timeframe="1m")
            spec=PythonOptimizationSpec(kind="python",axes=(python_axis("period",(5,),scope="strategy"),
                python_axis("signal_timeframe",(1,5)),python_axis("fee_rate",(0,"0.001"),"float")),
                min_trades=0,parallel_workers=2)
        else:
            draft=visual()
            spec=OptimizationSpec(axes=(ParameterAxis(field="margin",values=(10,)),
                ParameterAxis(scope="scenario",field="signal_timeframe",values=(1,5)),
                ParameterAxis(scope="scenario",field="fee_rate",values=(0,"0.001"))),min_trades=0)
        if adaptive:
            updates={"method":"tpe","tpe":TPEConfig(startup_trials=2),"pareto":True}
            if kind=="python": updates["parallel_workers"]=1
            spec=type(spec).model_validate({**spec.model_dump(),**updates})
        row=await store.create(draft)
        try:
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url="http://test") as client:
                body=OptimizationRequest(run=request(row["id"]),spec=spec)
                created=await client.post("/api/optimizations",json=body.model_dump(mode="json"))
                assert created.status_code==202,created.text
                key=created.json()["id"]; path=f"/api/optimizations/{key}"
                with patch("app.strategies.python_optimization.run_isolated",side_effect=fake_runner),patch("app.strategies.service.run_isolated",side_effect=fake_runner):
                    service.start()
                    done=await await_status(store,key,kind="optimization")
                    assert done["status"]=="completed",done
                    report=await service.optimization_result(key)
                    assert len(report.trials)==4
                    assert len({t.run_id for t in report.trials})==4
                    assert len({t.scenario.input_id for t in report.trials})==2
                    if adaptive:
                        assert report.pareto_front and all(t.sampling for t in report.trials)
                    pick=next(t for t in report.trials if t.index==3)
                    assert pick.scenario.signal_timeframe=="5m" and pick.scenario.config.fee_rate==Decimal(".001")
                    selected=await client.post(path+f"/trials/{pick.index}/backtest")
                    assert selected.status_code==202,selected.text
                    back=await await_status(store,selected.json()["id"])
                    assert back["status"]=="completed",back
                    assert back["summary"]["metadata"]["run_id"]==pick.run_id
                    assert back["summary"]["metadata"]["input_id"]==pick.scenario.input_id
                    assert back["request"]["config"]["fee_rate"]=="0.001"
                    assert len(calls)==1  # exact frozen input, not a second history fetch
                    saved=await client.post(path+f"/trials/{pick.index}/save",json={"expected_revision":1})
                    assert saved.status_code==201,saved.text
                    new=saved.json()["draft"]
                    assert new["research_origin"]["scenario"]==pick.scenario.model_dump(mode="json")
                    assert new["research_origin"]["optimization_id"]==key
                    if kind=="python":
                        assert new["parameters"]=={"period":{"value_type":"int","value":"5"}}
                        assert new["signal_timeframe"]=="5m"
                    else:
                        assert new["definition"]["signal_timeframe"]=="5m"
                    assert (await store.get(row["id"],1))["draft"]==row["draft"]
                    # A normal run of the saved revision with its exact scenario matches.
                    new_req=request(row["id"],2).model_copy(update={"config":pick.scenario.config})
                    ordinary=await service.enqueue(new_req)
                    back=await await_status(store,ordinary["id"])
                    assert back["status"]=="completed",back
                    assert back["summary"]["metadata"]["run_id"]==pick.run_id
                    if kind=="python":
                        checkpoint=(await client.get(path+"/checkpoint")).json()
                        assert checkpoint==[t.model_dump(mode="json") for t in reversed(report.trials)]
        finally:
            await service.stop()
            await engine.dispose()
    asyncio.run(exercise())


def test_scenario_checkpoints_resume_different_input_ids():
    inputs=asyncio.run(prepare(request("a"*32)))
    draft=PythonDraft(kind="python",name="Code",source="pass")
    spec=PythonOptimizationSpec(kind="python",axes=(python_axis("fee_rate",(0,"0.001","0.002"),"float"),),
                                min_trades=0,parallel_workers=2)
    saved=[]
    with patch("app.strategies.python_optimization.run_isolated",side_effect=fake_runner):
        full=optimize_python(inputs,draft,spec,broker_socket="/fake",worker_limit=1)
        with pytest.raises(ResearchPaused):
            optimize_python(inputs,draft,spec,broker_socket="/fake",checkpoint=lambda *a:saved.append(a) or True)
        assert len(saved)==2
        assert saved[0][2]==saved[1][2] and saved[0][1].scenario.input_id!=saved[1][1].scenario.input_id
        resumed=optimize_python(inputs,draft,spec,broker_socket="/fake",checkpoint=lambda *a:False,
            resume_trials=tuple(row[1] for row in saved),resume_identity=saved[-1][2],elapsed_ms=saved[-1][3])
        assert full==resumed
        changed=saved[0][1].model_copy(update={"scenario":saved[1][1].scenario})
        with pytest.raises(ValueError,match="Saved candidate scenario"):
            optimize_python(inputs,draft,spec,broker_socket="/fake",checkpoint=lambda *a:False,
                resume_trials=(changed,),resume_identity=saved[0][2],elapsed_ms=saved[0][3])
