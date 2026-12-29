"""Walk-Forward: disjoint OOS periods; no future data in earlier windows."""
from datetime import timedelta
from unittest.mock import patch

import pytest
from pydantic import ValidationError

from app.backtest.data import BacktestInput, HistoricalDataset, StrategySpec
from app.backtest.runner import BacktestCancelled
from app.strategies.models import OptimizationRequest, PythonDraft
from app.strategies.optimization import (OptimizationSpec, ParameterAxis, PythonOptimizationSpec,
    PythonParameterAxis, WalkForwardSpec, optimize_visual, slice_input, split_inputs)
from app.strategies.python_optimization import RESULT_ADAPTER, optimize_python
from app.strategies.sdk import SignalStrategy, run_strategy
from benchmarks.strategy_optimization import example
from test_strategy_service import request


def visual_spec(mode="rolling"):
    return OptimizationSpec(axes=(ParameterAxis(indicator_id="fast",field="period",values=(5,9)),),
        walk_forward=WalkForwardSpec(train_minutes=480,test_minutes=480,mode=mode),min_trades=0)


def test_periods_and_validation():
    inputs,_=example(1)
    start,end=inputs.dataset.start,inputs.dataset.end
    rolling=visual_spec().walk_forward.periods(start,end)
    expanding=visual_spec("expanding").walk_forward.periods(start,end)
    assert len(rolling)==2 and len(expanding)==2
    assert rolling[0].end==rolling[1].split
    assert rolling[1].start==rolling[0].split
    assert expanding[1].start==start
    assert expanding[1].split==rolling[1].split
    for train,test in ((1000,480),(1,1)):
        with pytest.raises(ValueError,match="2 to 16"):
            WalkForwardSpec(train_minutes=train,test_minutes=test).periods(start,end)
    with pytest.raises(ValidationError,match="mutually exclusive"):
        OptimizationSpec(axes=visual_spec().axes,walk_forward=visual_spec().walk_forward,holdout_start=start)
    with pytest.raises(ValidationError,match="2 to 16"):
        OptimizationRequest(run=request("a"*32),spec=visual_spec())


def test_windows_reproduce_and_future_mutation_does_not_change_earlier_result():
    inputs,template=example(1)
    spec=visual_spec()
    progress=[]
    result=optimize_visual(inputs,template,spec,progress=lambda n,t:progress.append((n,t)))
    assert progress==[(i,6) for i in range(7)]
    assert result==optimize_visual(inputs,template,spec)
    assert RESULT_ADAPTER.validate_json(result.model_dump_json())==result
    assert result.input_id==inputs.input_id
    assert not result.trials and not result.ranking
    wf=result.walk_forward_result
    assert wf.evaluated_windows==2 and wf.skipped_windows==0 and wf.unused_tail_minutes==0
    assert wf.analytics.curve_status=="complete"
    assert wf.analytics.curve[0].equity_index==100
    assert wf.analytics.curve[-1].equity_index==wf.analytics.final_index
    assert wf.analytics.total_trades==sum(w.holdout.trial.trade_count for w in wf.windows)
    assert wf.analytics.profitable_windows+wf.analytics.losing_windows+wf.analytics.flat_windows==2

    for window in wf.windows:
        original=slice_input(inputs,window.training_warmup_start,window.holdout.training_start,window.holdout.end)
        train,test=split_inputs(original,window.holdout.start)
        assert window.holdout.full_input_id==original.input_id
        assert window.input_id==train.input_id and window.holdout.input_id==test.input_id
        assert window.holdout.trial.index==window.ranking[0]
    boundary=wf.windows[0].holdout.end
    rows=tuple(c.model_copy(update={k:getattr(c,k)*2 for k in ("open","high","low","close")})
               if c.open_time>=boundary else c for c in inputs.dataset.candles)
    changed=BacktestInput.from_config(HistoricalDataset.model_validate({**inputs.dataset.model_dump(),"candles":rows}),inputs.account_config())
    again=optimize_visual(changed,template,spec)
    assert again.walk_forward_result.windows[0]==wf.windows[0]
    assert again.walk_forward_result.windows[1].input_id==wf.windows[1].input_id
    assert again.walk_forward_result.windows[1].holdout.input_id!=wf.windows[1].holdout.input_id


def test_limits_tail_empty_and_cancel():
    inputs,template=example(1)
    spec=visual_spec()
    with patch("app.strategies.optimization.MAX_BAR_EVALUATIONS",1),patch("app.strategies.optimization.run_visual") as run:
        with pytest.raises(ValueError,match="total candle"):
            optimize_visual(inputs,template,spec)
        run.assert_not_called()
    with patch("app.strategies.walk_forward.MAX_VISUAL_WALK_FORWARD_TRIALS",1):
        with pytest.raises(ValueError,match="total run"):
            optimize_visual(inputs,template,spec)
    missing=tuple(c for c in inputs.dataset.candles if c.open_time<inputs.dataset.start+timedelta(hours=16))
    gap=BacktestInput.from_config(HistoricalDataset.model_validate({**inputs.dataset.model_dump(),"candles":missing}),inputs.account_config())
    with patch("app.strategies.optimization.run_visual") as run:
        with pytest.raises(ValueError,match="no trading candles"):
            optimize_visual(gap,template,spec)
        run.assert_not_called()
    seen=[]
    with pytest.raises(BacktestCancelled):
        optimize_visual(inputs,template,spec,cancelled=lambda:3 in seen,progress=lambda n,t:seen.append(n))
    assert seen[-1]==3
    tail=spec.model_copy(update={"walk_forward":WalkForwardSpec(train_minutes=500,test_minutes=400,mode="expanding"),"min_trades":100000})
    result=optimize_visual(inputs,template,tail).walk_forward_result
    assert result.unused_tail_minutes==140 and result.skipped_windows==2
    assert result.windows[1].holdout.training_start==inputs.dataset.start


def test_python_walk_forward_uses_one_deadline_and_only_selected_holdout():
    inputs,_=example(1)
    spec=PythonOptimizationSpec(kind="python",axes=(PythonParameterAxis(field="period",value_type="int",values=(5,9)),),
        walk_forward=WalkForwardSpec(train_minutes=480,test_minutes=480),min_trades=0)
    definition=PythonDraft(kind="python",name="SDK",source="pass")
    calls=[]
    def runner(segment,source,**kwargs):
        calls.append((segment.dataset.start,segment.dataset.end,kwargs["parameters"]))
        return run_strategy(segment,SignalStrategy,signal_timeframe=kwargs["signal_timeframe"],
            strategy_spec=StrategySpec.from_parameters("isolated-python","1",kwargs["parameters"]),cancelled=kwargs["cancelled"])
    with patch("app.strategies.python_optimization.run_isolated",side_effect=runner),patch(
        "app.strategies.python_optimization.optimize_python",wraps=optimize_python) as child:
        result=optimize_python(inputs,definition,spec,broker_socket="/broker")
    assert len(calls)==6 and child.call_count==2
    assert child.call_args_list[0].kwargs["deadline"]==child.call_args_list[1].kwargs["deadline"]
    for i,w in enumerate(result.walk_forward_result.windows):
        assert calls[3*i][1]==calls[3*i+1][1]==w.holdout.start
        assert calls[3*i+2]==(w.holdout.start,w.holdout.end,spec.parameters_at(w.ranking[0]))
