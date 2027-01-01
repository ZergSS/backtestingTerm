"""Research validation uses only the training segment, with exact API replays."""
import asyncio
from datetime import timedelta
from decimal import Decimal
from io import BytesIO
from unittest.mock import patch

import httpx
import pytest
from fastapi import FastAPI
from openpyxl import load_workbook
from sqlalchemy.ext.asyncio import create_async_engine

from app.backtest.data import BacktestInput, HistoricalDataset
from app.strategies.http import router
from app.strategies.models import PythonDraft, OptimizationRequest
from app.strategies.optimization import (OptimizationSpec, PythonOptimizationSpec,
    ParameterAxis, TPEConfig, Trial, WalkForwardSpec, select_holdout, optimize_visual)
from app.strategies.store import StrategyStore, metadata
from app.strategies.service import StrategyService
from app.strategies.python_optimization import optimize_python
from app.strategies.research_export import research_export
from benchmarks.strategy_optimization import example
from test_scenario_optimization import fake_runner, python_axis
from test_strategy_service import prepare, request, visual, await_status


def test_selection_only_uses_training_metrics():
    spec=OptimizationSpec(axes=(ParameterAxis(field="margin",values=(1,2,3)),),
        pareto=True,holdout_start="2025-12-01T00:02:00Z",
        holdout_selection="pareto_min_drawdown",holdout_max_drawdown_pct=5)
    trials=[Trial(index=i,values=spec.values_at(i),status="completed",return_pct=Decimal(r),
        max_drawdown_pct=Decimal(d),score=Decimal(r)) for i,(r,d) in enumerate([(10,8),(8,3),(7,4)])]
    assert select_holdout(spec,trials,(0,1,2))==(1,)
    assert select_holdout(spec.model_copy(update={"holdout_max_drawdown_pct":0}),trials,(0,1,2))==()


def test_adaptive_oos_no_future_leakage():
    inputs,template=example(1)
    boundary=inputs.dataset.start+timedelta(hours=12)
    spec=OptimizationSpec(method="tpe",tpe=TPEConfig(startup_trials=2),pareto=True,min_trades=0,
        holdout_start=boundary,holdout_selection="pareto_min_drawdown",
        axes=(ParameterAxis(indicator_id="fast",field="period",values=(5,9,15)),
              ParameterAxis(scope="scenario",field="fee_rate",values=(0,"0.001"))),max_trials=4)
    result=optimize_visual(inputs,template,spec)
    rows=tuple(c.model_copy(update={k:getattr(c,k)*2 for k in ("open","high","low","close")})
               if c.open_time>=boundary else c for c in inputs.dataset.candles)
    changed=BacktestInput.from_config(HistoricalDataset.model_validate({**inputs.dataset.model_dump(),"candles":rows}),inputs.account_config())
    again=optimize_visual(changed,template,spec)
    assert (result.trials,result.ranking,result.pareto_front)==(again.trials,again.ranking,again.pareto_front)
    assert result.holdout.trial.index==again.holdout.trial.index
    assert result.holdout.trial.scenario.input_id!=again.holdout.trial.scenario.input_id


@pytest.mark.parametrize("kind",["visual","python"])
@pytest.mark.parametrize("wf",[False,True])
def test_research_api_segments_exports_and_saved_origin(tmp_path,monkeypatch,kind,wf):
    monkeypatch.setenv("STRATEGY_MAX_PARALLEL","2")
    async def exercise():
        engine=create_async_engine("sqlite+aiosqlite:///"+str(tmp_path/"research.db"))
        async with engine.begin() as conn: await conn.run_sync(metadata.create_all)
        store=StrategyStore(engine)
        service=StrategyService(store,prepare,broker_socket="/fake")
        service.python_available=lambda:True
        app=FastAPI();app.state.strategy_service=service;app.include_router(router)
        common=dict(method="tpe",tpe=TPEConfig(startup_trials=2),pareto=True,min_trades=0,
            holdout_selection="pareto_min_drawdown",max_trials=3)
        common.update(walk_forward=WalkForwardSpec(train_minutes=2,test_minutes=2)) if wf else common.update(holdout_start="2025-12-01T00:03:00Z")
        if kind=="python":
            draft=PythonDraft(kind="python",name="Code",source="pass",signal_timeframe="1m")
            spec=PythonOptimizationSpec(kind="python",parallel_workers=2,axes=(
                python_axis("signal_timeframe",(1,5)),python_axis("fee_rate",(0,"0.001"),"float")),**common)
        else:
            draft=visual()
            spec=OptimizationSpec(axes=(ParameterAxis(scope="scenario",field="signal_timeframe",values=(1,5)),
                ParameterAxis(scope="scenario",field="fee_rate",values=(0,"0.001"))),**common)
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
                    contexts=report.walk_forward_result.windows if wf else (report,)
                    for wi,context in enumerate(contexts):
                        t=context.holdout.trial
                        assert t and t.index in context.pareto_front
                        for segment in ("training","holdout"):
                            pick=t if segment=="holdout" else next(x for x in context.trials if x.index==t.index)
                            url=path+f"/trials/{t.index}/backtest?segment={segment}"+(f"&window={wi}" if wf else "")
                            selected=await client.post(url)
                            assert selected.status_code==202,selected.text
                            back=await await_status(store,selected.json()["id"])
                            assert back["status"]=="completed",back
                            assert back["summary"]["metadata"]["input_id"]==pick.scenario.input_id
                            assert back["summary"]["metadata"]["run_id"]==pick.run_id
                    csv=await client.get(path+"/export/trials-csv")
                    assert csv.status_code==200 and csv.content.startswith(b"\xef\xbb\xbf") and b"OOS" in csv.content
                    xlsx=await client.get(path+"/export/trials-xlsx")
                    assert xlsx.status_code==200
                    book=load_workbook(BytesIO(xlsx.content),read_only=True)
                    assert book.sheetnames==["Trials","Research"]
                    assert sum(1 for _ in book["Trials"].rows)==1+4*len(contexts)
                    book.close()
                    t=contexts[-1].holdout.trial
                    saved=await client.post(path+f"/trials/{t.index}/save"+(f"?window={len(contexts)-1}" if wf else ""),json={"expected_revision":1})
                    assert saved.status_code==201,saved.text
                    assert saved.json()["draft"]["research_origin"]["window"]==(len(contexts)-1 if wf else None)
        finally:
            await service.stop(); await engine.dispose()
    asyncio.run(exercise())


def test_extended_wf_budget_checked_before_execution():
    inputs,_=example(1)
    spec=PythonOptimizationSpec(kind="python",method="tpe",tpe=TPEConfig(startup_trials=2),
        axes=(python_axis("period",(5,9),scope="strategy"),),parallel_workers=2,
        walk_forward=WalkForwardSpec(train_minutes=480,test_minutes=480),
        research_budget={"bar_evaluations":1,"time_limit_seconds":60})
    with patch("app.strategies.python_optimization.run_isolated") as run:
        with pytest.raises(ValueError,match="total candle"):
            optimize_python(inputs,PythonDraft(kind="python",name="Code",source="pass"),spec,broker_socket="/fake")
        run.assert_not_called()


def test_parallel_python_tpe_only_sees_is_then_selected_oos():
    from threading import Lock
    inputs,_=example(1)
    boundary=inputs.dataset.start+timedelta(hours=12)
    spec=PythonOptimizationSpec(kind="python",method="tpe",tpe=TPEConfig(startup_trials=2),
        axes=(python_axis("signal_timeframe",(5,15,30)),python_axis("fee_rate",(0,"0.001"),"float")),
        max_trials=4,parallel_workers=2,pareto=True,holdout_selection="pareto_min_drawdown",
        holdout_start=boundary,min_trades=0)
    draft=PythonDraft(kind="python",name="Code",source="pass")
    lock=Lock(); seen=[]
    def runner(segment,*args,**kwargs):
        with lock:
            seen.append((segment.dataset.start,segment.dataset.end,kwargs["signal_timeframe"],segment.account_config().fee_rate))
        assert all(c.close_time<=segment.dataset.end for c in segment.dataset.candles)
        return fake_runner(segment,*args,**kwargs)
    with patch("app.strategies.python_optimization.run_isolated",side_effect=runner):
        result=optimize_python(inputs,draft,spec,broker_socket="/fake")
    assert len(seen)==5 and all(s[1]==boundary for s in seen[:4])
    selected=result.holdout.trial
    assert seen[-1]==(boundary,inputs.dataset.end,selected.scenario.signal_timeframe,selected.scenario.config.fee_rate)
