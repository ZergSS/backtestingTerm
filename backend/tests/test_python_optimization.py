from decimal import Decimal
from unittest.mock import patch

import pytest
from pydantic import ValidationError

from app.backtest.data import StrategySpec
from app.backtest.runner import BacktestCancelled
from app.strategies.isolated.protocol import SandboxError
from app.strategies.models import PythonDraft, OptimizationRequest
from app.strategies.optimization import PythonOptimizationSpec, PythonParameterAxis
from app.strategies.python_optimization import optimize_python, RESULT_ADAPTER
from app.strategies.sdk import SignalStrategy, run_strategy
from benchmarks.strategy_optimization import example
from test_strategy_service import request


def parameter(values=(5,9),field="period",value_type="int"):
    return PythonParameterAxis(field=field,value_type=value_type,values=values)


def test_python_spec_bounds_and_exact_types():
    spec=PythonOptimizationSpec(kind="python",axes=(parameter(),parameter(("0.1","0.2"),"factor","float")))
    assert spec.indices()==(0,1,2,3)
    assert spec.parameters_at(3)=={"period":9,"factor":0.2}
    assert type(spec.parameters_at(3)["period"]) is int
    assert type(spec.parameters_at(3)["factor"]) is float
    body=OptimizationRequest(run=request("a"*32),spec=spec)
    assert isinstance(OptimizationRequest.model_validate_json(body.model_dump_json()).spec,PythonOptimizationSpec)
    for kwargs in ({"field":"_private"},{"field":"environment"},{"values":("1.2",)},
                   {"values":(1,"1.00")},{"values":(10**13,)}):
        with pytest.raises(ValidationError):
            parameter(**kwargs)
    with pytest.raises(ValidationError):
        PythonOptimizationSpec(kind="python",axes=(parameter(),),max_trials=33)
    with pytest.raises(ValidationError):
        PythonOptimizationSpec(kind="python",axes=(parameter(),parameter()))
    with pytest.raises(ValidationError,match="full grid"):
        PythonOptimizationSpec(kind="python",optimizer="native",method="random",axes=(parameter(),))
    with pytest.raises(ValidationError,match="conflicts"):
        PythonOptimizationSpec(kind="python",optimizer="native",axes=(parameter(field="maximize"),))


def test_python_sweep_fresh_runs_rank_and_cancel():
    inputs,_=example(1)
    definition=PythonDraft(kind="python",name="SDK",source="pass")
    spec=PythonOptimizationSpec(kind="python",axes=(parameter(),),min_trades=0)
    calls=[]
    def runner(inputs,source,**kwargs):
        calls.append(kwargs)
        return run_strategy(inputs,SignalStrategy,signal_timeframe=kwargs["signal_timeframe"],
            strategy_spec=StrategySpec.from_parameters("isolated-python","1",kwargs["parameters"]),
            cancelled=kwargs["cancelled"])
    with patch("app.strategies.python_optimization.run_isolated",side_effect=runner):
        progress=[]
        result=optimize_python(inputs,definition,spec,broker_socket="/broker",
                               progress=lambda n,t:progress.append((n,t)))
        repeat=optimize_python(inputs,definition,spec,broker_socket="/broker")
        assert result==repeat==RESULT_ADAPTER.validate_json(result.model_dump_json())
        assert result.ranking==(0,1)
        assert [x["parameters"] for x in calls]==[{"period":5},{"period":9}]*2
        assert all(x["broker_socket"]=="/broker" and x["total_seconds"]<=900 for x in calls)
        assert len({t.run_id for t in result.trials})==2
        assert progress==[(0,2),(1,2),(2,2)]
        with pytest.raises(BacktestCancelled):
            optimize_python(inputs,definition,spec,broker_socket="/broker",cancelled=lambda:True)
    with pytest.raises(SandboxError,match="broker unavailable"):
        optimize_python(inputs,definition,spec,broker_socket=None)
    with patch("app.strategies.python_optimization.MAX_PYTHON_BAR_EVALUATIONS",1):
        with pytest.raises(ValueError,match="budget"):
            optimize_python(inputs,definition,spec,broker_socket="/broker")
    with patch("app.strategies.python_optimization.run_isolated",side_effect=SandboxError("broken")):
        with pytest.raises(SandboxError,match="broken"):
            optimize_python(inputs,definition,spec,broker_socket="/broker")


def test_native_parameters_are_forwarded_in_sandbox_and_change_identity(monkeypatch):
    bt=pytest.importorskip("backtesting")
    from types import ModuleType
    import sys
    from app.strategies.isolated.native_worker import NativeSession
    from app.strategies.isolated.native_host import run_native
    from app.strategies.isolated.protocol import decode,encode,MAX_REQUEST,MAX_REPLY,VERSION
    from test_native_backtesting import definition
    from test_backtest_runner import inputs,bar,START,MIN
    from app.trading import AccountConfig

    class TestStrategy(bt.Strategy):
        units=1
        def init(self): pass
        def next(self):
            if not self.position:
                self.buy(size=self.units)
            elif len(self.data)%3==0:
                self.position.close()
    module=ModuleType("native_fixture");module.TestStrategy=TestStrategy
    monkeypatch.setitem(sys.modules,"native_fixture",module)
    class Fixture:
        def __init__(self,*args,**kwargs): self.native=None
        def __enter__(self): return self
        def __exit__(self,*args): pass
        def exchange(self,frame,timeout):
            msg=decode(frame,MAX_REQUEST);kind=msg["kind"];data=msg["data"]
            if kind=="native_init": self.native=NativeSession(data);reply={}
            elif kind=="native_bars": reply=self.native.bars(data)
            elif kind=="native_run": reply=self.native.run(data.get("parameters"))
            elif kind=="native_optimize": reply=self.native.optimize(data)
            else: reply=self.native.page(data)
            return encode({"version":VERSION,"seq":msg["seq"],"ok":True,"result":reply},MAX_REPLY)

    frozen=inputs([bar(i,100+i) for i in range(12)],start=START+3*MIN,
                 config=AccountConfig(balance=1000,fee_rate=Decimal(".001"),max_leverage=1))
    spec=PythonOptimizationSpec(kind="python",axes=(parameter((1,2),"units"),))
    with patch("app.strategies.isolated.native_host.BrokerSandbox",Fixture):
        result=optimize_python(frozen,definition(),spec,broker_socket="/unused")
        assert result==optimize_python(frozen,definition(),spec,broker_socket="/unused")
        assert len(result.ranking)==2
        assert len({t.run_id for t in result.trials})==2
        for trial in result.trials:
            run=run_native(frozen,definition(),broker_socket="/unused",parameters=spec.parameters_at(trial.index))
            assert trial.run_id==run.run_id
            assert run.input_id==result.input_id
            assert trial.return_pct==run.native_report.statistics["return_pct"]
            assert run.native_report.trades[0]["quantity"]==Decimal(trial.values[0])
        direct=spec.model_copy(update={"optimizer":"native"})
        original=bt.Backtest.optimize
        called=[]
        def actual(self, **kwargs):
            called.append(kwargs)
            return original(self, **kwargs)
        with patch.object(bt.Backtest,"optimize",actual):
            native=optimize_python(frozen,definition(),direct,broker_socket="/unused")
            assert native==optimize_python(frozen,definition(),direct,broker_socket="/unused")
        assert len(called)==2 and called[0]["method"]=="grid"
        assert native.native_result.version=="0.6.6"
        assert native.native_result.best_index in (0,1)
        assert all(v is not None for v in native.native_result.scores)
        assert native.trials==result.trials and native.ranking==result.ranking
        assert RESULT_ADAPTER.validate_json(native.model_dump_json())==native
        no_trades=optimize_python(frozen,definition(),direct.model_copy(update={"min_trades":99}),broker_socket="/unused")
        assert no_trades.native_result.best_index is None
        assert no_trades.native_result.scores==(None,None)
        assert not no_trades.ranking
        longer=inputs([bar(i,100+i) for i in range(30)],start=START+3*MIN,
                      config=AccountConfig(balance=1000,fee_rate=Decimal(".001"),max_leverage=1))
        split=START+15*MIN
        direct_holdout=direct.model_copy(update={"holdout_start":split})
        seen=[]
        native_optimize=NativeSession.optimize
        def screened(session,data):
            seen.append(session.rows[-1][0])
            return native_optimize(session,data)
        with patch.object(NativeSession,"optimize",screened):
            holdout=optimize_python(longer,definition(),direct_holdout,broker_socket="/unused")
        assert seen==[int((split-MIN).timestamp())]
        assert holdout.holdout.trial.index==holdout.ranking[0]
        from app.strategies.optimization import split_inputs
        train,forward=split_inputs(longer,split)
        assert holdout.input_id==train.input_id and holdout.holdout.input_id==forward.input_id
        verify=run_native(forward,definition(),broker_socket="/unused",parameters=direct.parameters_at(holdout.ranking[0]))
        assert verify.run_id==holdout.holdout.trial.run_id
        from app.strategies.optimization import WalkForwardSpec
        walk=direct.model_copy(update={"walk_forward":WalkForwardSpec(train_minutes=9,test_minutes=8)})
        seen.clear()
        with patch.object(NativeSession,"optimize",screened):
            wf=optimize_python(longer,definition(),walk,broker_socket="/unused").walk_forward_result
        assert len(wf.windows)==2
        assert wf.analytics.curve_status=="complete"
        assert wf.analytics.observed_points>0
        assert wf.analytics.curve[-1].equity_index==wf.analytics.final_index

        assert seen==[int((w.holdout.start-MIN).timestamp()) for w in wf.windows]
        assert all(w.native_result is not None and w.holdout.trial.index==w.ranking[0] for w in wf.windows)
        with pytest.raises(ValueError,match="Unknown numeric"):
            run_native(frozen,definition(),broker_socket="/unused",parameters={"unknown":1})
        with pytest.raises(ValueError,match="Integer"):
            run_native(frozen,definition(),broker_socket="/unused",parameters={"units":1.5})
