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
