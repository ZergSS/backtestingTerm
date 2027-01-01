"""Pinned adaptive proposals, exact Pareto and durable replay."""
import asyncio
from decimal import Decimal
from unittest.mock import patch

import pytest
from pydantic import ValidationError

from app.strategies.models import PythonDraft
from app.strategies.optimization import (OptimizationSpec, PythonOptimizationSpec,
    ParameterAxis, TPEConfig, Trial, pareto_front, optimize_visual)
from app.strategies.python_optimization import optimize_python, ResearchPaused
from app.strategies.tpe import TPEPlanner
from test_scenario_optimization import fake_runner, python_axis
from test_strategy_service import prepare, request, visual


def test_pareto_exact():
    spec=OptimizationSpec(axes=(ParameterAxis(field="margin",values=(1,2,3,4,5,6)),),pareto=True)
    rows=[Trial(index=i,values=spec.values_at(i),status=status,return_pct=Decimal(r),
                max_drawdown_pct=Decimal(d),score=Decimal(r))
          for i,(r,d,status) in enumerate([(10,5,"completed"),(10,6,"completed"),
                (9,3,"completed"),(9,3,"completed"),(7,4,"completed"),(20,0,"unranked")])]
    assert pareto_front(spec,rows)==(0,2,3)


@pytest.mark.parametrize("pareto",[False,True])
def test_tpe_replays_unique_proposals(pareto):
    spec=OptimizationSpec(method="tpe",tpe=TPEConfig(startup_trials=2),pareto=pareto,
        axes=(ParameterAxis(field="margin",values=(1,2,3,4,5,6,7,8)),),max_trials=8)
    def advance(planner,count):
        rows=[]
        for _ in range(count):
            i=planner.ask()
            rows.append(planner.tell(Trial(index=i,values=spec.values_at(i),status="completed",
                score=Decimal(i),return_pct=Decimal(i),max_drawdown_pct=Decimal(i))))
        return rows
    full=advance(TPEPlanner(spec),8)
    assert len({t.index for t in full})==8
    resumed=TPEPlanner(spec); resumed.restore(full[:4])
    assert full[4:]==advance(resumed,4)
    bad=full[0].model_copy(update={"sampling":None})
    with pytest.raises(ValueError,match="sequence"):
        TPEPlanner(spec).restore([bad])


def test_tpe_python_checkpoint():
    inputs=asyncio.run(prepare(request("a"*32)))
    draft=PythonDraft(kind="python",name="Code",source="pass")
    spec=PythonOptimizationSpec(kind="python",method="tpe",tpe=TPEConfig(startup_trials=2),
        axes=(python_axis("fee_rate",(0,"0.001","0.002","0.003"),"float"),),
        pareto=True,min_trades=0,max_trials=4)
    saved=[]
    with patch("app.strategies.python_optimization.run_isolated",side_effect=fake_runner) as runner:
        full=optimize_python(inputs,draft,spec,broker_socket="/fake")
        with pytest.raises(ResearchPaused):
            optimize_python(inputs,draft,spec,broker_socket="/fake",
                checkpoint=lambda *a:saved.append(a) or len(saved)==2)
        assert len(saved)==2
        before=runner.call_count
        resumed=optimize_python(inputs,draft,spec,broker_socket="/fake",checkpoint=lambda *a:False,
            resume_trials=tuple(row[1] for row in saved),resume_identity=saved[-1][2],elapsed_ms=saved[-1][3])
        assert full==resumed
        assert runner.call_count-before==2
        assert len(full.pareto_front)==4
    assert PythonOptimizationSpec.model_validate({**spec.model_dump(),"parallel_workers":2}).parallel_workers==2


def test_tpe_visual():
    inputs=asyncio.run(prepare(request("a"*32)))
    spec=OptimizationSpec(method="tpe",tpe=TPEConfig(startup_trials=2),pareto=True,min_trades=0,
        axes=(ParameterAxis(field="margin",values=(5,10,15,20)),),max_trials=3)
    result=optimize_visual(inputs,visual().definition,spec)
    assert result==optimize_visual(inputs,visual().definition,spec)
    assert len(result.trials)==3 and result.pareto_front
    assert OptimizationSpec.model_validate({**spec.model_dump(),"holdout_start":"2025-12-01T00:02:00Z"}).holdout_start is not None


def test_parallel_tpe_partial_wave_restart():
    from threading import Barrier, Lock
    from time import sleep
    inputs=asyncio.run(prepare(request("a"*32)))
    draft=PythonDraft(kind="python",name="Code",source="pass")
    spec=PythonOptimizationSpec(kind="python",method="tpe",tpe=TPEConfig(startup_trials=2),
        axes=(python_axis("period",(1,2,3,4,5,6,7),scope="strategy"),),
        pareto=True,min_trades=0,max_trials=7,parallel_workers=3)
    with patch("app.strategies.python_optimization.run_isolated",side_effect=fake_runner):
        full=optimize_python(inputs,draft,spec,broker_socket="/fake",worker_limit=1)
    barrier=Barrier(3); lock=Lock(); active=peak=0; saved=[]
    def parallel_runner(*args,**kwargs):
        nonlocal active,peak
        with lock:
            active+=1; peak=max(peak,active)
        try:
            barrier.wait(timeout=5)
            if kwargs["parameters"]["period"]==int(full.trials[0].values[0]): sleep(.05)
            return fake_runner(*args,**kwargs)
        finally:
            with lock: active-=1
    def crash(*args):
        saved.append(args)
        raise RuntimeError("simulated crash after durable first row")
    with patch("app.strategies.python_optimization.run_isolated",side_effect=parallel_runner):
        with pytest.raises(RuntimeError,match="simulated crash"):
            optimize_python(inputs,draft,spec,broker_socket="/fake",checkpoint=crash)
    assert peak==3 and active==0 and len(saved)==1
    with patch("app.strategies.python_optimization.run_isolated",side_effect=fake_runner) as runner:
        resumed=optimize_python(inputs,draft,spec,broker_socket="/fake",worker_limit=2,
            checkpoint=lambda *a:False,resume_trials=(saved[0][1],),resume_identity=saved[0][2],elapsed_ms=saved[0][3])
        assert runner.call_count==6
        assert resumed==full
        again=optimize_python(inputs,draft,spec,broker_socket="/fake",worker_limit=3)
        assert again==full
