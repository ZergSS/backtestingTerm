"""A holdout is a single forward evaluation, never a second search."""
from datetime import timedelta

from unittest.mock import patch

import pytest
from pydantic import ValidationError

from app.backtest.data import BacktestInput, HistoricalDataset
from app.backtest.runner import BacktestCancelled
from app.strategies.models import OptimizationRequest, PythonDraft
from app.strategies.optimization import OptimizationSpec, ParameterAxis, optimize_visual, split_inputs
from app.strategies.python_optimization import RESULT_ADAPTER, optimize_python
from app.strategies.sdk import SignalStrategy, run_strategy
from app.backtest.data import StrategySpec
from app.strategies.optimization import PythonOptimizationSpec, PythonParameterAxis
from benchmarks.strategy_optimization import example
from test_strategy_service import request


def test_holdout_has_no_future_leakage_and_only_tests_training_winner():
    inputs, template = example(2)
    boundary = inputs.dataset.start + timedelta(days=1)
    spec = OptimizationSpec(holdout_start=boundary, axes=(ParameterAxis(indicator_id="fast", field="period", values=(5,9)),))
    train, forward = split_inputs(inputs, boundary)
    assert train.dataset.end == forward.dataset.start == boundary
    assert max(r.close_time for r in train.dataset.candles) == boundary
    assert min(r.open_time for r in forward.dataset.trading_candles()) == boundary
    assert tuple(forward.dataset.warmup_candles()) == train.dataset.candles[-300:]
    assert train.account_config() == forward.account_config() == inputs.account_config()
    progress = []
    result = optimize_visual(inputs, template, spec, progress=lambda n,t: progress.append((n,t)))
    assert progress == [(0,3),(1,3),(2,3),(3,3)]
    assert result == optimize_visual(inputs, template, spec)
    assert RESULT_ADAPTER.validate_json(result.model_dump_json()) == result
    assert result.input_id == train.input_id
    assert result.holdout.input_id == forward.input_id
    assert result.holdout.full_input_id == inputs.input_id
    assert result.holdout.trial.index == result.ranking[0]
    assert result.holdout.trial.values == result.trials[result.ranking[0]].values
    # Change every out-of-sample candle. Training results/IDs must remain identical.
    rows = tuple(c.model_copy(update={k:getattr(c,k)*2 for k in ("open","high","low","close")})
                 if c.open_time>=boundary else c for c in inputs.dataset.candles)
    changed = BacktestInput.from_config(HistoricalDataset.model_validate({
        **inputs.dataset.model_dump(), "candles":rows}), inputs.account_config())
    again = optimize_visual(changed, template, spec)
    assert (again.input_id,again.trials,again.ranking)==(result.input_id,result.trials,result.ranking)
    assert again.holdout.input_id != result.holdout.input_id
    assert again.holdout.trial.index == result.holdout.trial.index
    assert again.holdout.trial.run_id != result.holdout.trial.run_id


def test_holdout_validation_limits_skip_and_cancel():
    inputs, template=example(1)
    split=inputs.dataset.start+timedelta(hours=12)
    spec=OptimizationSpec(axes=(ParameterAxis(indicator_id="fast",field="period",values=(5,)),),holdout_start=split,min_trades=100000)
    assert optimize_visual(inputs,template,spec).holdout.trial is None
    for bad in (inputs.dataset.start, inputs.dataset.end, split+timedelta(seconds=1)):
        with pytest.raises(ValueError):
            split_inputs(inputs,bad)
    req=request("a"*32)
    for bad in (req.start, req.end, req.start+timedelta(seconds=1)):
        with pytest.raises(ValidationError):
            OptimizationRequest(run=req,spec=spec.model_copy(update={"holdout_start":bad}))
    train, forward=split_inputs(inputs,split)
    with patch("app.strategies.optimization.MAX_BAR_EVALUATIONS",len(train.dataset.candles)+len(forward.dataset.candles)-1):
        with pytest.raises(ValueError,match="budget"):
            optimize_visual(inputs,template,spec)
    seen=[]
    with pytest.raises(BacktestCancelled):
        optimize_visual(inputs,template,spec,cancelled=lambda:seen==[1],
                        progress=lambda n,t:seen.append(n) if n else None)


def test_sdk_sees_training_only_then_single_holdout():
    inputs,_=example(1)
    boundary=inputs.dataset.start+timedelta(hours=12)
    spec=PythonOptimizationSpec(kind="python",axes=(PythonParameterAxis(field="period",value_type="int",values=(5,9)),),
                                holdout_start=boundary,min_trades=0)
    definition=PythonDraft(kind="python",name="SDK",source="pass")
    calls=[]
    def runner(segment,source,**kwargs):
        calls.append((segment.dataset.start,segment.dataset.end,kwargs["parameters"]))
        return run_strategy(segment,SignalStrategy,signal_timeframe=kwargs["signal_timeframe"],
            strategy_spec=StrategySpec.from_parameters("isolated-python","1",kwargs["parameters"]),
            cancelled=kwargs["cancelled"])
    with patch("app.strategies.python_optimization.run_isolated",side_effect=runner):
        result=optimize_python(inputs,definition,spec,broker_socket="/broker")
    assert len(calls)==3
    assert all(call[1]==boundary for call in calls[:2])
    assert calls[-1]==(boundary,inputs.dataset.end,spec.parameters_at(result.ranking[0]))
    assert result.holdout.trial.index==result.ranking[0]
    assert result.holdout.trial.run_id!=result.trials[result.ranking[0]].run_id
