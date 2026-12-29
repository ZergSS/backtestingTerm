"""Native engine tests with a fixed trusted fixture; optional real library in test env."""
from decimal import Decimal as D
from threading import Event
from types import ModuleType
from unittest.mock import patch
import gzip
import json
import sys

import pytest

from app.models.market import Timeframe
from app.project_snapshot import strategy_wrapper, validate_snapshot
from app.python_projects import project_toml
from app.strategies.isolated.native_host import (
    signal_bars, validate_native_scenario, run_native, NativeChannel, SandboxError,
)
from app.strategies.isolated.protocol import decode, encode, MAX_REQUEST, MAX_REPLY, VERSION
from app.strategies.models import PythonDraft
from app.strategies.service import make_artifacts
from app.trading import AccountConfig
from test_backtest_runner import inputs, bar, START, MIN
from test_project_snapshot import fixture


def definition():
    return PythonDraft(kind="python", engine="backtesting", name="Native",
        source=strategy_wrapper("native_fixture","TestStrategy"),
        project_snapshot="a"*64,environment_image="sha256:"+"b"*64,
        project_module="native_fixture",project_class="TestStrategy",signal_timeframe="1m")


def test_native_snapshot_separates_engines():
    snap=fixture()
    sdk=validate_snapshot(snap)
    native=snap.model_copy(update={"engine":"backtesting"})
    with pytest.raises(ValueError,match="Runtime"):
        validate_snapshot(native)
    native.files["pyproject.toml"]=project_toml("demo","3.12",["backtesting>=0.6.5,<0.7"])
    assert validate_snapshot(native)!=sdk
    assert validate_snapshot(native)!=validate_snapshot(native.model_copy(update={"engine":"sdk"}))
    with pytest.raises(ValueError):
        PythonDraft(kind="python",name="native",engine="backtesting",source="pass")


def test_native_scenario_and_split_bucket():
    data=inputs([bar(i) for i in range(25)],start=START+7*MIN,
                config=AccountConfig(max_leverage=1))
    rows,warmup=signal_bars(data,Timeframe.M5,False,None)
    assert warmup==1
    assert [r.open_time for r in rows]==[START+i*MIN for i in [0,10,15,20]]
    validate_native_scenario(data.dataset.instrument,data.account_config())
    with pytest.raises(ValueError,match="плечо"):
        validate_native_scenario(data.dataset.instrument,AccountConfig(max_leverage=2))
    with pytest.raises(ValueError,match="slippage"):
        validate_native_scenario(data.dataset.instrument,AccountConfig(max_leverage=1,slippage_bps=1))


def test_native_reply_validation():
    class Fake:
        def exchange(self,frame,timeout):
            return encode({"version":VERSION,"seq":1,"ok":True,"result":{}},MAX_REPLY)
    with pytest.raises(SandboxError,match="sequence"):
        NativeChannel(Fake()).call("native_init",{})


def test_native_actual_library_and_report(monkeypatch):
    bt=pytest.importorskip("backtesting")
    from app.strategies.isolated.native_worker import NativeSession

    class TestStrategy(bt.Strategy):
        def init(self): pass
        def next(self):
            if not self.position:
                self.buy(size=1)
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
            elif kind=="native_run": reply=self.native.run()
            else: reply=self.native.page(data)
            return encode({"version":VERSION,"seq":msg["seq"],"ok":True,"result":reply},MAX_REPLY)

    frozen=inputs([bar(i,100+i) for i in range(12)],start=START+3*MIN,
                 config=AccountConfig(balance=1000,fee_rate=D(".001"),max_leverage=1))
    with patch("app.strategies.isolated.native_host.BrokerSandbox",Fixture):
        result=run_native(frozen,definition(),broker_socket="/unused")
        again=run_native(frozen,definition(),broker_socket="/unused")
    assert result.native_report.to_json()==again.native_report.to_json()
    assert result.processed_bars==9
    report=result.native_report
    assert report.metadata["engine"]=="backtesting"
    assert report.metadata["warmup_bars"]==3
    assert len(report.statistics["curve"])==10
    assert report.trades
    assert all(t["opened_at"]>frozen.dataset.start for t in report.trades)
    assert report.trades[0]["entry"]==D(104)
    assert report.statistics["overall"]["commissions"]>0
    summary,full,exports=make_artifacts(result,Event())
    assert summary["metadata"]["engine"]=="backtesting"
    assert json.loads(gzip.decompress(full))["trades"]
    assert set(exports)=={"preview","equity","trades","statistics"}
    assert "commission" in gzip.decompress(exports["trades"]).decode()


def test_native_no_trading_in_init(monkeypatch):
    bt=pytest.importorskip("backtesting")
    from app.strategies.isolated.native_worker import NativeSession
    class TestStrategy(bt.Strategy):
        def init(self): self.buy(size=1)
        def next(self): pass
    module=ModuleType("native_fixture");module.TestStrategy=TestStrategy
    monkeypatch.setitem(sys.modules,"native_fixture",module)
    session=NativeSession(dict(module="native_fixture",class_name="TestStrategy",cash=1000,commission=0,warmup_bars=1))
    session.bars({"rows":[[1700000000+i*60,100,101,99,100,10] for i in range(6)]})
    with pytest.raises(ValueError,match="init"):
        session.run()


def test_broker_gates_native_protocol(monkeypatch, tmp_path):
    from app.strategies.isolated.broker import OPEN,CLOSE,CLOSED,handle_connection
    from app.strategies.isolated.environment_registry import PythonEnvironment
    from test_strategy_broker import FakeFactory,IMAGE
    profile=PythonEnvironment(name="native",image_id=IMAGE,base_image_id="sha256:"+"b"*64,
        requirements=[],imports=[],packages={},created_at="2026-12-29",engine="backtesting",
        project_sha="c"*64,python_version="3.12",project_module="strategy",project_class="MyStrategy")
    monkeypatch.setattr("app.strategies.isolated.broker.read_registry",lambda *a,**k:[profile])

    class Lines:
        def __init__(self,open_request,kind):
            self.messages=iter([open_request,{"version":VERSION,"seq":0,"kind":kind,"data":{}},CLOSE])
            self.out=[]
        def read(self,limit,deadline): return encode(next(self.messages),limit)
        def write(self,raw,deadline): self.out.append(decode(raw,MAX_REPLY))

    for opening,kind,success in [({**OPEN,"profile_image":IMAGE},"native_init",True),
                                 (OPEN,"native_init",False),
                                 ({**OPEN,"profile_image":IMAGE},"init",False)]:
        lines=Lines(opening,kind);fake=FakeFactory()
        monkeypatch.setattr("app.strategies.isolated.broker.SocketLines",lambda *a:lines)
        handle_connection(None,IMAGE,stopping=Event(),sandbox_factory=fake,profile_registry=tmp_path/"registry")
        assert bool(fake.frames)==success
        assert lines.out[-1]==CLOSED if success else lines.out[-1]["op"]=="error"
        assert fake.closed==fake.opened
