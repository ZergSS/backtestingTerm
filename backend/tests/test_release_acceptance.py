"""Contract checks for the local release smoke; no actual Docker or exchange."""
from datetime import date
from hashlib import sha256
from io import BytesIO
import json
from zipfile import ZipFile

import httpx
import pytest

from app.strategies.acceptance import acceptance, FILES, PREFIX, wait
from app.project_archive_acceptance import restore
from app.python_projects import project_toml

NAME=PREFIX+"12345678"
ROOT="/api/python-projects/"+NAME
LOCK=f'version = 1\n[[package]]\nname = "{NAME}"\nversion = "0.1.0"\nsource = {{virtual = "."}}\n'.encode()
LOCK_SHA=sha256(LOCK).hexdigest()


def archive():
    buf=BytesIO()
    with ZipFile(buf,"w") as z:
        z.writestr("pyproject.toml",project_toml(NAME,"3.12",["backtesting"],["pytest"]))
        z.writestr("uv.lock",LOCK)
        z.writestr(".python-version","3.12\n")
        for path,content in FILES.items():
            z.writestr(path,content)
    return buf.getvalue()


def test_restore_in_disposable_manager(tmp_path):
    def runner(path,version,log,upgrade=None):
        assert upgrade=="__restore_locked__"
        assert (path/"uv.lock").read_bytes()==LOCK
        log.write_text("uv sync --locked")
    assert restore(archive(),NAME,root=tmp_path,runner=runner)==LOCK_SHA


class FakeApi:
    def __init__(self):
        self.files={}
        self.strategy={}
        self.runs={}
        self.job=None
        self.added=False
        self.checked=[]
        self.run_types=[]

    def __call__(self,r):
        path=r.url.path
        method=r.method
        data=json.loads(r.content) if r.content and r.headers.get("content-type")=="application/json" else {}
        def ok(value,code=200):
            return httpx.Response(code,json=value)
        if path=="/api/health":return ok({"status":"ok"})
        if path=="/api/ready":return ok({"status":"ready"})
        if path=="/api/strategies/capabilities":return ok({"python_enabled":True})
        if path=="/api/python-projects/import":return ok({"detail":"exists"},409)
        if path=="/api/python-projects":
            if method=="POST":assert data["name"]==NAME and data["dependencies"]
            return ok([],202 if method=="POST" else 200)
        if path==ROOT:return ok({"status":"ready","lock_sha":LOCK_SHA})
        if path==ROOT+"/packages":
            assert data["group"]=="dev" and "pytest" in data["package"]
            self.added=True;return ok({},202)
        if path==ROOT+"/environment":
            assert self.added
            return ok({"packages":[{"name":p,"status":"installed"} for p in ("pytest","backtesting")]})
        if path==ROOT+"/files":
            self.files[data["path"]]="";return ok({})
        if path==ROOT+"/file":
            if method=="PUT":
                assert data["revision"]=="a"*64
                self.files[data["path"]]=data["content"];return ok({})
            return ok({"revision":"a"*64,"content":self.files[r.url.params["path"]]})
        if path==ROOT+"/archive":
            assert self.files==FILES
            return httpx.Response(200,content=archive())
        if path==ROOT+"/check":
            engine=data["engine"];self.checked.append(engine)
            self.job={"id":"check-"+engine,"phase":"check","status":"completed","engine":engine,
                      "snapshot":("a" if engine=="sdk" else "b")*64,"image_id":"sha256:"+"c"*64}
            return ok(self.job,202)
        if path==ROOT+"/test":
            assert data["snapshot"]==self.job["snapshot"]
            self.job={**self.job,"id":"test-"+self.job["engine"],"phase":"test"}
            return ok(self.job,202)
        if path==ROOT+"/checks":return ok(self.job)
        if path==ROOT+"/connect":
            assert self.job["phase"]=="test"
            e=self.job["engine"];self.strategy[e]={"id":e,"revision":1,"draft":{
                "engine":e,"project_snapshot":self.job["snapshot"],"environment_image":self.job["image_id"]}}
            return ok(self.strategy[e],201)
        if path=="/api/strategies" and method=="POST":
            assert data["kind"]=="visual"
            return ok({"id":"visual","revision":1},201)
        if path.startswith("/api/strategies/"):return ok(self.strategy[path.rsplit("/",1)[1]])
        if path=="/api/backtests":
            engine=data["strategy_id"];self.run_types.append(engine)
            key=engine+str(len(self.run_types));self.runs[key]=engine
            return ok({"id":key},202)
        if path.startswith("/api/backtests/"):
            _,_,_,key,*rest=path.split("/")
            engine=self.runs[key]
            meta={"input_id":"input","strategy_name":"visual-rules" if engine=="visual" else "isolated-python",
                  "strategy_parameters":{"image_id":"sha256:"+"c"*64}}
            if engine=="backtesting":
                meta.update(engine=engine,strategy_version="b"*64,image_id="sha256:"+"c"*64)
            report={"metadata":meta,"statistics":{"curve":[{},{}]},"trades":[{}],"account":{"final_equity":"1000"}}
            if not rest:return ok({"status":"completed","processed_bars":10,"total_bars":10,"summary":{"metadata":meta}})
            if rest[0] in ("report","preview"):return ok(report)
            if rest==["export","input"]:return ok({"dataset":{"candles":[{}]}})
            if rest[0]=="export":return httpx.Response(200,content=b"col\n",headers={"content-type":"text/csv"})
        raise AssertionError((method,path))


def test_api_acceptance_contract():
    fake=FakeApi()
    with httpx.Client(base_url="http://localhost",transport=httpx.MockTransport(fake)) as client:
        assert acceptance(client,exchange="moex",day=date(2025,12,1),timeout=1,repeat=True,name=NAME)==NAME
    assert fake.checked==["sdk","backtesting"]
    assert fake.run_types==["sdk","sdk","backtesting","backtesting","visual"]


def test_acceptance_fails_on_job_error():
    with httpx.Client(base_url="http://localhost",transport=httpx.MockTransport(
            lambda r:httpx.Response(200,json={"status":"failed","error":"test failed"}))) as client:
        with pytest.raises(RuntimeError,match="test failed"):
            wait(client,"/job",1,done={"completed"},failures={"failed"})


def test_readiness_waits_for_backend_and_other_services(monkeypatch):
    from app.strategies.acceptance import wait_for_services
    counts={}
    def respond(r):
        assert r.method=="GET"
        path=r.url.path
        counts[path]=counts.get(path,0)+1
        if path=="/api/health":
            if counts[path]==1:
                raise httpx.ConnectError("Connection refused",request=r)
            return httpx.Response(200,json={"status":"ok"})
        if path=="/api/ready":
            return httpx.Response(503 if counts[path]==1 else 200,json={"status":"ready"})
        if path=="/api/strategies/capabilities":
            return httpx.Response(200,json={"python_enabled":counts[path]>1})
        return httpx.Response(502 if counts[path]==1 else 200,json=[])
    monkeypatch.setattr("app.strategies.acceptance.sleep",lambda _:None)
    with httpx.Client(base_url="http://localhost",transport=httpx.MockTransport(respond)) as client:
        wait_for_services(client,1)
    assert counts=={"/api/health":5,"/api/ready":4,"/api/strategies/capabilities":3,"/api/python-projects":2}


def test_readiness_fails_bounded_on_unavailable_service():
    from app.strategies.acceptance import wait_for_services
    with httpx.Client(base_url="http://localhost",transport=httpx.MockTransport(
            lambda r:httpx.Response(503,json={}))) as client:
        with pytest.raises(TimeoutError,match=r"Services not ready: /api/health: HTTP 503"):
            wait_for_services(client,.01)


def test_readiness_does_not_retry_incompatible_api():
    from app.strategies.acceptance import wait_for_services
    with httpx.Client(base_url="http://localhost",transport=httpx.MockTransport(
            lambda r:httpx.Response(404))) as client:
        with pytest.raises(RuntimeError,match="HTTP 404"):
            wait_for_services(client,1)


def test_replay_readiness_selects_only_required_services(monkeypatch):
    from app.strategies.acceptance import wait_for_services
    monkeypatch.setattr("app.strategies.acceptance.sleep", lambda _: None)
    seen = []
    def respond(r):
        assert r.method == "GET"
        seen.append(r.url.path)
        if r.url.path == "/api/health":
            return httpx.Response(200, json={"status": "ok"})
        if r.url.path == "/api/ready":
            return httpx.Response(200, json={"status": "ready"})
        assert r.url.path == "/api/strategies/capabilities"
        return httpx.Response(200, json={"python_enabled": True,
                                        "python_replay_enabled": seen.count(r.url.path) == 2})
    with httpx.Client(base_url="http://localhost", transport=httpx.MockTransport(respond)) as client:
        wait_for_services(client, 1, require_python=False, require_projects=False)
        assert seen == ["/api/health", "/api/ready"]
        seen.clear()
        wait_for_services(client, 1, require_projects=False, require_replay=True)
    assert seen == ["/api/health", "/api/ready", "/api/strategies/capabilities"] * 2


@pytest.mark.parametrize("engine, mismatch", [("sdk", False), ("sdk", True), ("backtesting", False)])
def test_published_replay_acceptance_contract(engine, mismatch):
    from app.strategies.acceptance import run_project_replay, scenario
    payload = scenario("moex", date(2025, 12, 1), {"id": "a"*32, "revision": 1})
    image = "sha256:" + "c"*64
    command = {"action": "Submit", "target_id": "id", "accepted": True, "reason": None,
               "parameters": {"request": {"side": "long"}}, "index": 0,
               "time": "2025-12-01T00:01:00+00:00"}
    report = {"metadata": {"warmup_bars": 10, "processed_bars": 20},
              "account": {"final_equity": "1000", "final_cash": "1000", "closed_net_pnl": "0"},
              "trades": [{}], "commands": [command]}
    info = {"kind": "python", "image_id": image, "strategy_id": payload["strategy_id"],
            "revision": 1, "warmup_bars": 10}
    root = "/api/replay/temp"
    processed = 0
    active = False
    deleted = False
    def respond(r):
        nonlocal processed, active, deleted
        method, path = r.method, r.url.path
        body = json.loads(r.content) if r.content else {}
        def ok(data, code=200):
            return httpx.Response(code, json=data)
        def state():
            return {"strategy_active": active, "strategy_attachment": info,
                    "strategy_processed_bars": processed, "strategy_error": None}
        if (method, path) == ("POST", "/api/replay"):
            assert body == {**payload["instrument"], "timeframe": "1m",
                            "start": payload["start"], "end": payload["end"]}
            return ok({"id": "temp"})
        if (method, path) == ("POST", root + "/strategy"):
            assert body == {k: payload[k] for k in ("strategy_id", "revision", "config")} | {"warmup_days": 1}
            if engine == "backtesting":
                return ok({"detail": "Backtest only"}, 422)
            active = True
            return ok({"state": state()})
        if (method, path) == ("POST", root + "/command"):
            assert active
            if body["action"] == "seek":
                processed = 20 if body["position"] == payload["end"] else 10
            else:
                assert body == {"action": "timeframe", "timeframe": "15m"}
            return ok(state())
        if (method, path) == ("GET", root + "/trading"):
            assert processed == 20
            return ok({"equity": 1000, "cash": 1000, "realized_pnl": 0, "trade_count": 1})
        if (method, path) == ("GET", root + "/strategy/diagnostics"):
            if not active:
                return ok({"detail": "No active strategy"}, 409)
            return ok({"kind": "python", "diagnostics_error": None,
                       "events": {"truncated": False, "rows": [
                           {"kind": "command", **command, "accepted": not mismatch}, {"kind": "exit"}]}})
        if (method, path) == ("POST", root + "/trading/orders"):
            assert active
            return ok({}, 409)
        if (method, path) == ("DELETE", root + "/trading/account"):
            active = False
            return ok({})
        if (method, path) == ("GET", root):
            return ok({"state": state()})
        if (method, path) == ("DELETE", root):
            deleted = True
            return ok({})
        raise AssertionError((method, path))
    with httpx.Client(base_url="http://localhost", transport=httpx.MockTransport(respond)) as client:
        if mismatch:
            with pytest.raises(RuntimeError, match="SDK journal command differs"):
                run_project_replay(client, payload, engine, image, report)
        else:
            run_project_replay(client, payload, engine, image, report)
            assert not active
    assert deleted


@pytest.mark.parametrize("offline", [False, True])
def test_replay_matrix_cli_waits_before_all_four_checks(monkeypatch, offline):
    from benchmarks import replay_visual_api_smoke as smoke
    seen = []
    def ready(client, timeout, **kwargs):
        assert kwargs == {"require_python": True, "require_projects": False, "require_replay": True}
        seen.append("ready")
    def check(client, exchange, day, timeout, kind, archived):
        assert archived is offline
        assert day == date(2025, 12, 1)
        seen.append((kind, exchange))
    monkeypatch.setattr(smoke, "wait_for_services", ready)
    monkeypatch.setattr(smoke, "check", check)
    monkeypatch.setattr("sys.argv", ["smoke", "--kind", "both", "--exchange", "both"] + (["--offline"] if offline else []))
    smoke.main()
    assert seen == ["ready", ("visual", "moex"), ("visual", "bybit"), ("python", "moex"), ("python", "bybit")]
