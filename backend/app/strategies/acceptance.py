"""Local release acceptance via the deployed API; only synthetic strategies, no real orders."""
import argparse
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from hashlib import sha256
from math import isclose
from time import monotonic, sleep
from uuid import uuid4

import httpx

from app.project_archive import unpack

PREFIX = "acceptance-v090-"
PROJECTS = "/api/python-projects"
SDK = '''from decimal import Decimal
from app.strategies.sdk import SignalStrategy, OrderRequest, Submit, Close
from signals import direction

class MyStrategy(SignalStrategy):
    def __init__(self, environment, margin=10000, entry_after=1):
        super().__init__(environment)
        self.margin = Decimal(str(margin))
        self.entry_after = entry_after
        self.ticks = 0
        self.submitted = False

    def on_signal(self, context):
        self.ticks += 1
        if context.account.positions:
            return [Close(position_id=p.id) for p in context.account.positions if not p.close_pending]
        if not self.submitted and self.ticks >= self.entry_after and direction(2, 1) == 1:
            self.submitted = True
            return [Submit(request=OrderRequest(side="long", margin=self.margin))]
'''
NATIVE = '''from backtesting import Strategy
from signals import direction

class MyStrategy(Strategy):
    units = 1
    entry_after = 1

    def init(self):
        self.ticks = 0
        self.submitted = False

    def next(self):
        self.ticks += 1
        if self.position:
            self.position.close()
        elif not self.submitted and self.ticks >= self.entry_after and direction(2, 1) == 1:
            self.submitted = True
            self.buy(size=self.units)
'''
FILES = {
    "src/sdk_strategy.py": SDK,
    "src/native_strategy.py": NATIVE,
    "src/signals.py": "def direction(current, previous):\n    return (current > previous) - (current < previous)\n",
    "tests/test_strategy.py": """from signals import direction
from sdk_strategy import MyStrategy as SDK
from native_strategy import MyStrategy as Native
from app.strategies.sdk import SignalStrategy
from backtesting import Strategy

def test_direction():
    assert direction(2, 1) == 1
    assert direction(1, 2) == -1
    assert direction(1, 1) == 0

def test_engines():
    assert issubclass(SDK, SignalStrategy)
    assert issubclass(Native, Strategy)
""",
}


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def call(client, method, path, *, status=None, **kwargs):
    response = client.request(method, path, **kwargs)
    if response.is_error or (status is not None and response.status_code != status):
        raise RuntimeError(f"{method} {path}: HTTP {response.status_code}: {response.text[:1500]}")
    return response



def wait_for_services(client, timeout, *, require_python=True, require_projects=True, require_replay=False):
    """Retry read-only probes during Compose startup, never retry project creation."""
    deadline=monotonic()+timeout
    previous=None
    last="No readiness response"
    probes=[
        ("/api/health",lambda data:data.get("status")=="ok","Backend unavailable"),
        ("/api/ready",lambda data:data.get("status")=="ready","Database unavailable"),
    ]
    if require_python or require_replay:
        probes.append(("/api/strategies/capabilities",
                       lambda data:(not require_python or data.get("python_enabled") is True)
                                   and (not require_replay or data.get("python_replay_enabled") is True),
                       "Python broker or Replay broker unavailable"))
    if require_projects:
        probes.append((PROJECTS,lambda data:True,"Python project service unavailable"))
    while monotonic()<deadline:
        for path,check,message in probes:
            remaining=deadline-monotonic()
            if remaining<=0:
                break
            try:
                response=client.get(path,timeout=min(3,remaining))
            except httpx.TransportError as exc:
                last=f"{path}: {type(exc).__name__}"
                break
            if response.status_code in (502,503,504):
                last=f"{path}: HTTP {response.status_code}"
                break
            if response.status_code!=200:
                raise RuntimeError(f"Readiness {path}: HTTP {response.status_code}")
            data=response.json()
            if not check(data):
                last=(data.get("python_error") or message) if isinstance(data,dict) else message
                break
        else:
            return
        if last!=previous:
            print(f"Waiting for services: {last}",flush=True)
            previous=last
        remaining=deadline-monotonic()
        if remaining>0:
            sleep(min(1,remaining))
    raise TimeoutError(f"Services not ready: {last}; inspect docker compose ps and backend/controller logs")

def wait(client, path, timeout, *, state_key="status", done, failures, job_id=None):
    deadline = monotonic() + timeout
    last = None
    while monotonic() < deadline:
        job = call(client, "GET", path).json()
        if job is None or (job_id and job.get("id") != job_id):
            sleep(1)
            continue
        state = job[state_key]
        if state != last:
            print(f"  {path}: {state}", flush=True)
            last = state
        if state in done:
            return job
        if state in failures:
            raise RuntimeError(f"{path}: {job.get('error') or state}\n{job.get('log', '')[-3000:]}")
        sleep(1)
    raise TimeoutError(f"{path}: still in progress (not PASS); inspect service logs")


def project_file(client, root, filename, content):
    call(client, "POST", root + "/files", json={"action": "create", "path": filename})
    row = call(client, "GET", root + "/file", params={"path": filename}).json()
    call(client, "PUT", root + "/file", json={"path": filename, "revision": row["revision"], "content": content})
    saved = call(client, "GET", root + "/file", params={"path": filename}).json()
    require(saved["content"] == content, "Saved file differs: " + filename)


def scenario(exchange, day, strategy):
    start = datetime.combine(day, time.min, tzinfo=UTC)
    moex = exchange == "moex"
    return {
        "strategy_id": strategy["id"], "revision": strategy["revision"],
        "instrument": {"exchange": exchange, "market": "shares" if moex else "linear",
                       "symbol": "SBER" if moex else "BTCUSDT"},
        "warmup_start": (start-timedelta(days=1)).isoformat(),
        "start": start.isoformat(), "end": (start+timedelta(days=1)).isoformat(),
        "config": {"balance": "1000000", "fee_rate": "0.0005", "max_leverage": "1",
                   "quantity_step": "10" if moex else "0.001",
                   "min_quantity": "10" if moex else "0.001",
                   "price_step": "0.01" if moex else "0.1"},
    }


def run_backtest(client, payload, engine, snapshot, image, timeout):
    key = call(client, "POST", "/api/backtests", status=202, json=payload).json()["id"]
    print(f"  Backtest {engine}: {key}", flush=True)
    job = wait(client, "/api/backtests/"+key, timeout, done={"completed"}, failures={"failed","cancelled"})
    report = call(client, "GET", f"/api/backtests/{key}/report").json()
    preview = call(client, "GET", f"/api/backtests/{key}/preview").json()
    meta = report["metadata"]
    require(job["processed_bars"] > 0 and job["processed_bars"] == job["total_bars"], "Processed base rows mismatch")
    require(len(report["trades"]) >= 1 if engine == "visual" else len(report["trades"]) == 1,
            "Expected virtual round-trip(s)")
    require(meta["input_id"] == job["summary"]["metadata"]["input_id"] == preview["metadata"]["input_id"], "Report identity mismatch")
    require(len(report["statistics"]["curve"]) > 1, "Missing equity curve")
    if engine == "backtesting":
        require(meta.get("engine") == engine and meta.get("strategy_version") == snapshot
                and meta.get("image_id") == image, "Wrong native image or snapshot")
        kinds = ("trades","equity","statistics")
    elif engine == "visual":
        require(meta.get("strategy_name") == "visual-rules", "Wrong visual engine")
        kinds = ("trades","equity","statistics","orders","commands")
    else:
        require(meta.get("strategy_name") == "isolated-python"
                and meta.get("strategy_parameters",{}).get("image_id") == image, "Wrong SDK image")
        kinds = ("trades","equity","statistics","orders","commands")
    frozen = call(client, "GET", f"/api/backtests/{key}/export/input").json()
    require(bool(frozen["dataset"]["candles"]), "Empty persisted input")
    for kind in kinds:
        response = call(client, "GET", f"/api/backtests/{key}/export/{kind}")
        require(bool(response.content) and "text/csv" in response.headers.get("content-type",""), "Missing CSV "+kind)
    print(f"PASS: {engine}, {len(report['trades'])} virtual trade(s), equity={report['account']['final_equity']}, input={meta['input_id']}", flush=True)
    return report


def run_project_replay(client, payload, engine, image, report):
    """Acceptance of the published immutable multi-file SDK image, not editor source.
    The same saved native project must be refused by the incremental engine.
    """
    base = {key: payload[key] for key in ("strategy_id","revision","config")}
    body = {**base, "warmup_days": 1}
    start, end = datetime.fromisoformat(payload["start"]), datetime.fromisoformat(payload["end"])
    replay = call(client,"POST","/api/replay",json={**payload["instrument"],"timeframe":"1m",
                      "start":payload["start"],"end":payload["end"]},timeout=120).json()
    path = "/api/replay/"+replay["id"]
    try:
        if engine == "backtesting":
            denied = client.post(path+"/strategy",json=body,timeout=120)
            require(denied.status_code == 422 and "Backtest only" in denied.text,
                    "Native project must be explicitly refused for Replay")
            require(not call(client,"GET",path).json()["state"]["strategy_active"],
                    "Native rejection left an active account")
            print("PASS: native Backtesting.py remains Backtest-only; no Replay account created",flush=True)
            return
        state = call(client,"POST",path+"/strategy",json=body,timeout=120).json()["state"]
        info = state["strategy_attachment"]
        require(info["kind"]=="python" and info["image_id"]==image
                and info["strategy_id"]==base["strategy_id"] and info["revision"]==base["revision"],
                "Replay did not attach the published SDK revision/image")
        meta = report["metadata"]
        require(info["warmup_bars"]==meta["warmup_bars"] and state["strategy_processed_bars"]==0,
                "Replay warmup or initial cursor differs")
        state = call(client,"POST",path+"/command",json={"action":"seek",
                     "position":(start+(end-start)/2).isoformat()},timeout=120).json()
        processed=state["strategy_processed_bars"]
        require(processed>0 and not state["strategy_error"],"SDK Replay did not advance")
        retry=call(client,"POST",path+"/strategy",json=body,timeout=120).json()["state"]
        require(retry["strategy_processed_bars"]==processed and retry["strategy_attachment"]==info,
                "Attachment retry changed the SDK instance")
        changed=call(client,"POST",path+"/command",json={"action":"timeframe","timeframe":"15m"},timeout=120).json()
        require(changed["strategy_processed_bars"]==processed and changed["strategy_attachment"]==info,
                "Chart timeframe changed SDK state")
        state=call(client,"POST",path+"/command",json={"action":"seek","position":end.isoformat()},timeout=120).json()
        require(not state["strategy_error"] and state["strategy_processed_bars"]==meta["processed_bars"],
                "Published SDK Replay did not finish")
        account=call(client,"GET",path+"/trading").json()
        for key,expected in (("equity","final_equity"),("cash","final_cash"),("realized_pnl","closed_net_pnl")):
            require(isclose(float(account[key]),float(report["account"][expected]),rel_tol=1e-12,abs_tol=1e-9),
                    "Published SDK Replay account differs: "+key)
        require(account["trade_count"]==len(report["trades"])>0,"SDK Replay trades differ")
        diagnostics=call(client,"GET",path+"/strategy/diagnostics",params={"as_of":end.isoformat(),"limit":1000}).json()
        require(diagnostics["kind"]=="python" and not diagnostics["diagnostics_error"]
                and not diagnostics["events"]["truncated"],"SDK diagnostics unavailable or truncated")
        events=diagnostics["events"]["rows"]
        commands=[event for event in events if event["kind"]=="command"]
        require(len(commands)==len(report["commands"]),"SDK command count differs")
        for observed,expected in zip(commands,report["commands"],strict=True):
            require(all(observed[k]==expected[k] for k in ("action","target_id","accepted","reason","parameters","index"))
                    and datetime.fromisoformat(observed["time"])==datetime.fromisoformat(expected["time"]),
                    "SDK journal command differs")
        require(len([e for e in events if e["kind"]=="exit"])==len(report["trades"]),"SDK exits differ")
        require(client.post(path+"/trading/orders",json={"side":"long","margin":"10"}).status_code==409,
                "Manual order accepted during automatic Replay")
        call(client,"DELETE",path+"/trading/account")
        require(not call(client,"GET",path).json()["state"]["strategy_active"],"SDK account reset failed")
        require(client.get(path+"/strategy/diagnostics",params={"as_of":end.isoformat()}).status_code==409,
                "SDK diagnostics survived account reset")
        print(f"PASS: published SDK project Replay, immutable image, timeframe, exact commands, "
              f"virtual trades={account['trade_count']}, equity={account['equity']}; reset",flush=True)
    finally:
        call(client,"DELETE",path)


def run_optimization(client,payload,engine,timeout,repeat=False, native=False, parallel_workers=1):
    axis=dict(field="margin" if engine=="sdk" else "units",indicator_id=None,value_type="int",
              values=[10000,20000] if engine=="sdk" else [1,2])
    body={"run":payload,"spec":{"kind":"python","method":"grid","objective":"return_pct","axes":[axis]}}
    if native:
        body["spec"]["optimizer"]="native"
    def sweep(workers=1):
        body["spec"]["parallel_workers"]=workers
        job=call(client,"POST","/api/optimizations",status=202,json=body).json()
        path="/api/optimizations/"+job["id"]
        completed=wait(client,path,timeout,done={"completed"},failures={"failed","cancelled"})
        require(completed["processed_trials"]==completed["total_trials"]==2,"Python trial count mismatch")
        report=call(client,"GET",path+"/report").json()
        require(report["kind"]=="python" and report["template"]["engine"]==engine,"Wrong optimization engine")
        require(len(report["ranking"])==2 and len({t["run_id"] for t in report["trials"]})==2,
                "Expected two rankable independent Python candidates")
        if native:
            result=report.get("native_result")
            require(result and result["version"]=="0.6.6" and len(result["scores"])==2 and result["best_index"] in (0,1),
                    "Missing native Backtest.optimize result")
        return path,report

    path,report=sweep()
    if repeat:
        _,again=sweep()
        require(report==again,"Repeated Python optimization differs")
    if parallel_workers>1:
        parallel_path,parallel_report=sweep(parallel_workers)
        require(parallel_report["spec"]["parallel_workers"]==parallel_workers,"Wrong worker count")
        normalized={**parallel_report,"spec":{**parallel_report["spec"],"parallel_workers":1}}
        require(normalized==report,"Parallel economic report differs from sequential")
        saved=call(client,"GET",parallel_path+"/checkpoint").json()
        require(saved==list(reversed(parallel_report["trials"])),"Parallel checkpoint order differs")
        print(f"PASS: {engine} parallel {parallel_workers} workers; identical trials, ranking and input; durable checkpoints",flush=True)
        path,report=parallel_path,parallel_report
    index=report["native_result"]["best_index"] if native else report["ranking"][0]
    best=next(t for t in report["trials"] if t["index"]==index)
    selected=call(client,"POST",path+f"/trials/{best['index']}/backtest",status=202).json()
    backtest="/api/backtests/"+selected["id"]
    wait(client,backtest,timeout,done={"completed"},failures={"failed","cancelled"})
    full=call(client,"GET",backtest+"/report").json()
    require(full["metadata"]["run_id"]==best["run_id"] and full["metadata"]["input_id"]==report["input_id"],
            "Candidate identity mismatch")
    require(Decimal(full["statistics"]["return_pct"])==Decimal(best["return_pct"]),"Candidate return mismatch")
    require(call(client,"GET",path+"/export/input").json()==call(client,"GET",backtest+"/export/input").json(),
            "Candidate input differs")
    print(f"PASS: {engine} {'Backtest.optimize()' if native else 'Python optimization'}, 2/2; exact candidate Backtest; {best['values']}; input={report['input_id']}",flush=True)



def run_scenario_optimization(client,payload,engine,timeout):
    """Compare two signal frames and two fixed scenario fee rates."""
    axes=[{"scope":"scenario","field":"signal_timeframe","values":[5,15]},
          {"scope":"scenario","field":"fee_rate","values":["0.0005","0.001"]}]
    spec={"method":"grid","objective":"return_pct","min_trades":0,"axes":axes}
    if engine!="visual":
        spec.update(kind="python",optimizer="platform")
        for axis,kind in zip(axes,("int","float"),strict=True):
            axis["value_type"]=kind
    key=call(client,"POST","/api/optimizations",status=202,json={"run":payload,"spec":spec}).json()["id"]
    path="/api/optimizations/"+key
    wait(client,path,timeout,done={"completed"},failures={"failed","cancelled"})
    report=call(client,"GET",path+"/report").json()
    trials=report["trials"]
    require(len(trials)==4 and len({t["run_id"] for t in trials})==4,"Scenario trial identity mismatch")
    require(len({t["scenario"]["input_id"] for t in trials})==2,"Scenario inputs must differ only by fees")
    for trial in trials:
        snapshot=trial["scenario"]
        require(snapshot["signal_timeframe"]==trial["values"][0]+"m" and
                Decimal(snapshot["config"]["fee_rate"])==Decimal(trial["values"][1]),"Scenario snapshot differs")
    trial=trials[-1]
    selected=call(client,"POST",path+f"/trials/{trial['index']}/backtest",status=202).json()
    backtest="/api/backtests/"+selected["id"]
    wait(client,backtest,timeout,done={"completed"},failures={"failed","cancelled"})
    full=call(client,"GET",backtest+"/report").json()
    require(full["metadata"]["run_id"]==trial["run_id"] and
            full["metadata"]["input_id"]==trial["scenario"]["input_id"],"Exact scenario Backtest differs")
    require(Decimal(full["statistics"]["return_pct"])==Decimal(trial["return_pct"]),"Scenario economic result differs")
    base=call(client,"GET",path+"/export/input").json()
    chosen=call(client,"GET",backtest+"/export/input").json()
    require(base["dataset"]==chosen["dataset"],"Frozen history changed")
    saved=call(client,"POST",path+f"/trials/{trial['index']}/save",status=201,
               json={"expected_revision":payload["revision"]}).json()
    origin=saved["draft"]["research_origin"]
    require(origin["scenario"]==trial["scenario"] and origin["optimization_id"]==key,
            "Saved revision must preserve source candidate")
    draft=saved["draft"]["definition"] if engine=="visual" else saved["draft"]
    require(draft["signal_timeframe"]==trial["scenario"]["signal_timeframe"],"Saved timeframe differs")
    print(f"PASS: {engine} 4 scenario trials, exact timeframe, fee, frozen data, Backtest and saved origin",flush=True)

def run_tpe_optimization(client,payload,engine,timeout,parallel_workers=1):
    axes=[{"scope":"scenario","field":"signal_timeframe","values":[5,15,30]},
          {"scope":"scenario","field":"fee_rate","values":["0.0005","0.001"]}]
    spec={"method":"tpe","tpe":{"version":"4.6.0","algorithm":"1","startup_trials":2},
          "seed":42,"max_trials":4,"pareto":True,"objective":"return_pct","min_trades":0,"axes":axes}
    if engine!="visual":
        spec.update(kind="python",optimizer="platform",parallel_workers=parallel_workers)
        for axis,kind in zip(axes,("int","float"),strict=True):
            axis["value_type"]=kind
    def sweep():
        key=call(client,"POST","/api/optimizations",status=202,json={"run":payload,"spec":spec}).json()["id"]
        path="/api/optimizations/"+key
        wait(client,path,timeout,done={"completed"},failures={"failed","cancelled"})
        report=call(client,"GET",path+"/report").json()
        return path,report
    path,report=sweep()
    _,again=sweep()
    require(report==again,"Repeated TPE report differs")
    trials=report["trials"]
    require(len(trials)==4 and len({t["index"] for t in trials})==4 and all(t["sampling"] for t in trials),
            "TPE unique proposals/trace missing")
    require(bool(report["pareto_front"]),"Missing Pareto candidates")
    trial=next(t for t in trials if t["index"]==report["pareto_front"][0])
    selected=call(client,"POST",path+f"/trials/{trial['index']}/backtest",status=202).json()
    backtest="/api/backtests/"+selected["id"]
    wait(client,backtest,timeout,done={"completed"},failures={"failed","cancelled"})
    full=call(client,"GET",backtest+"/report").json()
    require(full["metadata"]["run_id"]==trial["run_id"] and
            full["metadata"]["input_id"]==trial["scenario"]["input_id"] and
            Decimal(full["statistics"]["return_pct"])==Decimal(trial["return_pct"]),
            "Exact Pareto candidate Backtest differs")
    if engine!="visual":
        require(call(client,"GET",path+"/checkpoint").json()==list(reversed(trials)),
                "TPE checkpoint order differs")
    print(f"PASS: {engine} reproducible TPE, 4 unique trials, Pareto, exact candidate Backtest",flush=True)


def run_research_validation(client,payload,engine,timeout,parallel_workers=1):
    """TPE/Pareto with scenario axes, frozen IS/OOS and exact candidate replays."""
    axes=[{"scope":"scenario","field":"signal_timeframe","values":[5,15]},
          {"scope":"scenario","field":"fee_rate","values":["0.0005","0.001"]}]
    spec={"method":"tpe","tpe":{"version":"4.6.0","algorithm":"1","startup_trials":2},
          "seed":42,"max_trials":3,"pareto":True,"objective":"return_pct","min_trades":0,
          "holdout_selection":"pareto_min_drawdown","axes":axes}
    if engine!="visual":
        spec.update(kind="python",optimizer="platform",parallel_workers=parallel_workers,
                    research_budget={"bar_evaluations":2_000_000,"time_limit_seconds":900})
        for axis,kind in zip(axes,("int","float"),strict=True): axis["value_type"]=kind
    for wf in (False,True):
        plan={**spec,**({"walk_forward":{"train_minutes":480,"test_minutes":480,"mode":"rolling"}} if wf
            else {"holdout_start":(datetime.fromisoformat(payload["start"])+timedelta(hours=12)).isoformat()})}
        def sweep():
            key=call(client,"POST","/api/optimizations",status=202,json={"run":payload,"spec":plan}).json()["id"]
            path="/api/optimizations/"+key
            completed=wait(client,path,timeout,done={"completed"},failures={"failed","cancelled"})
            require(completed["processed_trials"]==completed["total_trials"]==(8 if wf else 4),"Research progress differs")
            return path,call(client,"GET",path+"/report").json()
        path,result=sweep()
        _,again=sweep()
        require(result==again,"Repeated research report differs")
        contexts=result["walk_forward_result"]["windows"] if wf else [result]
        for wi,context in enumerate(contexts):
            h=context["holdout"]
            front=[t for t in context["trials"] if t["index"] in context["pareto_front"]]
            best=min(front,key=lambda t:(Decimal(t["max_drawdown_pct"]),-Decimal(t["return_pct"]),t["index"]))
            require(h["trial"]["index"]==best["index"],"OOS candidate not selected by IS rule")
            for segment,trial in (("training",best),("holdout",h["trial"])):
                url=path+f"/trials/{trial['index']}/backtest?segment={segment}"+(f"&window={wi}" if wf else "")
                key=call(client,"POST",url,status=202).json()["id"]
                backtest="/api/backtests/"+key
                wait(client,backtest,timeout,done={"completed"},failures={"failed","cancelled"})
                report=call(client,"GET",backtest+"/report").json()
                require(report["metadata"]["run_id"]==trial["run_id"] and
                        report["metadata"]["input_id"]==trial["scenario"]["input_id"],
                        "Exact TPE validation replay differs")
        require(call(client,"GET",path+"/export/trials-csv").content.startswith(b"\xef\xbb\xbf"),"CSV export missing")
        require(call(client,"GET",path+"/export/trials-xlsx").content.startswith(b"PK"),"Excel export missing")
        print(f"PASS: {engine} {'Walk-Forward' if wf else 'IS/OOS'} TPE/Pareto, repeated reports, exact segments, CSV/XLSX",flush=True)


def run_holdout(client,payload,engine,timeout,repeat=False):
    from app.backtest.data import BacktestInput
    from app.strategies.optimization import split_inputs
    boundary=datetime.fromisoformat(payload["start"])+timedelta(hours=12)
    axis={"field":"units" if engine=="backtesting" else "margin","indicator_id":None,
          "values":[1,2] if engine=="backtesting" else [10000,20000]}
    spec={"method":"grid","objective":"return_pct","min_trades":0,
          "holdout_start":boundary.isoformat(),"axes":[axis]}
    if engine!="visual":
        axis["value_type"]="int"
        spec.update(kind="python",optimizer="native" if engine=="backtesting" else "platform")
    def sweep():
        job=call(client,"POST","/api/optimizations",status=202,json={"run":payload,"spec":spec}).json()
        path="/api/optimizations/"+job["id"]
        completed=wait(client,path,timeout,done={"completed"},failures={"failed","cancelled"})
        require(completed["processed_trials"]==completed["total_trials"]==3,"Holdout step count mismatch")
        result=call(client,"GET",path+"/report").json()
        require(bool(result["ranking"]) and result["holdout"]["trial"]["index"]==result["ranking"][0],
                "Holdout must evaluate only the training winner")
        if engine=="backtesting":
            require(result["native_result"]["version"]=="0.6.6","Missing native IS optimizer")
        return path,result
    path,result=sweep()
    if repeat:
        _,again=sweep()
        require(result==again,"Repeated holdout report differs")
    holdout=result["holdout"]
    full=BacktestInput.model_validate_json(call(client,"GET",path+"/export/input").content)
    train,forward=split_inputs(full,boundary)
    require(full.input_id==holdout["full_input_id"] and train.input_id==result["input_id"]
            and forward.input_id==holdout["input_id"],"Holdout input identity mismatch")
    best=holdout["trial"]["index"]
    for segment,frozen,trial in (("training",train,next(t for t in result["trials"] if t["index"]==best)),
                                 ("holdout",forward,holdout["trial"])):
        key=call(client,"POST",path+f"/trials/{best}/backtest?segment={segment}",status=202).json()["id"]
        backtest="/api/backtests/"+key
        wait(client,backtest,timeout,done={"completed"},failures={"failed","cancelled"})
        report=call(client,"GET",backtest+"/report").json()
        exported=BacktestInput.model_validate_json(call(client,"GET",backtest+"/export/input").content)
        require(frozen==exported and report["metadata"]["run_id"]==trial["run_id"]
                and report["metadata"]["input_id"]==frozen.input_id
                and Decimal(report["statistics"]["return_pct"])==Decimal(trial["return_pct"]),
                "Holdout segment replay differs")
    print(f"PASS: {engine} In-Sample / Out-of-Sample; winner {best}; exact frozen segment Backtests; full={full.input_id}",flush=True)


def run_walk_forward(client,payload,engine,timeout,repeat=False):
    from decimal import Context, ROUND_HALF_EVEN, localcontext
    from app.backtest.data import BacktestInput
    from app.strategies.optimization import slice_input,split_inputs
    axis={"field":"units" if engine=="backtesting" else "margin","indicator_id":None,
          "values":[1,2] if engine=="backtesting" else [10000,20000]}
    spec={"method":"grid","objective":"return_pct","min_trades":0,
          "walk_forward":{"train_minutes":480,"test_minutes":480,"mode":"rolling"},"axes":[axis]}
    if engine!="visual":
        axis["value_type"]="int"
        spec.update(kind="python",optimizer="native" if engine=="backtesting" else "platform")
    def sweep():
        job=call(client,"POST","/api/optimizations",status=202,json={"run":payload,"spec":spec}).json()
        path="/api/optimizations/"+job["id"]
        completed=wait(client,path,timeout,done={"completed"},failures={"failed","cancelled"})
        require(completed["processed_trials"]==completed["total_trials"]==6,"Walk-Forward step count mismatch")
        result=call(client,"GET",path+"/report").json()
        wf=result["walk_forward_result"]
        require(len(wf["windows"])==wf["evaluated_windows"]==2 and not result["ranking"],
                "Expected two independently selected winners")
        return path,result
    path,result=sweep()
    if repeat:
        _,again=sweep()
        require(result==again,"Repeated Walk-Forward report differs")
    full=BacktestInput.model_validate_json(call(client,"GET",path+"/export/input").content)
    require(full.input_id==result["input_id"],"Full input identity mismatch")
    previous_end=None
    index_value=peak=Decimal(100)
    max_drawdown=Decimal(0)
    observed=total_trades=0
    analytics=result["walk_forward_result"]["analytics"]
    require(analytics["curve_status"]=="complete","Missing complete Walk-Forward analytics")
    for w in result["walk_forward_result"]["windows"]:
        h=w["holdout"]
        require(h["trial"]["index"]==w["ranking"][0],"Wrong window winner")
        if engine=="backtesting":
            require(w["native_result"]["version"]=="0.6.6","Missing native IS optimizer")
        segment=slice_input(full,datetime.fromisoformat(w["training_warmup_start"]),
                            datetime.fromisoformat(h["training_start"]),datetime.fromisoformat(h["end"]))
        train,forward=split_inputs(segment,datetime.fromisoformat(h["start"]))
        require(segment.input_id==h["full_input_id"] and train.input_id==w["input_id"]
                and forward.input_id==h["input_id"],"Window input identity mismatch")
        require(previous_end is None or previous_end==forward.dataset.start,"OOS windows overlap or gap")
        previous_end=forward.dataset.end
        best=h["trial"]["index"]
        for name,frozen,trial in (("training",train,next(t for t in w["trials"] if t["index"]==best)),
                                   ("holdout",forward,h["trial"])):
            key=call(client,"POST",path+f"/trials/{best}/backtest?window={w['index']}&segment={name}",status=202).json()["id"]
            backtest="/api/backtests/"+key
            wait(client,backtest,timeout,done={"completed"},failures={"failed","cancelled"})
            report=call(client,"GET",backtest+"/report").json()
            exported=BacktestInput.model_validate_json(call(client,"GET",backtest+"/export/input").content)
            require(frozen==exported and report["metadata"]["run_id"]==trial["run_id"]
                    and report["metadata"]["input_id"]==frozen.input_id
                    and Decimal(report["statistics"]["return_pct"])==Decimal(trial["return_pct"]),
                    "Walk-Forward replay differs")
            if name=="holdout":
                with localcontext(Context(prec=28,rounding=ROUND_HALF_EVEN)):
                    points=report["statistics"]["curve"]
                    initial=frozen.account_config().balance
                    opening=index_value
                    for point in points:
                        equity=Decimal(point["equity"])
                        require(equity>0,"Acceptance fixture should maintain positive equity")
                        index_value=opening*(equity/initial)
                        peak=max(peak,index_value)
                        max_drawdown=max(max_drawdown,(peak-index_value)/peak*100)
                    observed+=len(points)
                    total_trades+=trial["trade_count"]
    require(Decimal(analytics["final_index"])==index_value and
            Decimal(analytics["max_drawdown_pct"])==max_drawdown and analytics["observed_points"]==observed
            and analytics["total_trades"]==total_trades,"OOS analytics differ from exact replay")
    for kind in ("walk-forward","oos-curve","walk-forward-summary"):
        response=call(client,"GET",path+"/export/"+kind)
        require("text/csv" in response.headers.get("content-type","") and response.content.startswith(b"\xef\xbb\xbf"),
                "Missing Walk-Forward CSV export "+kind)
    print(f"PASS: {engine} Walk-Forward analytics; index={index_value}; drawdown={max_drawdown}; points={observed}; CSV exports",flush=True)
    print(f"PASS: {engine} Walk-Forward 2/2; exact IS/OOS Backtests for both windows; input={full.input_id}",flush=True)


def run_saved_candidate(client,payload,engine,timeout):
    strategy_path="/api/strategies/"+payload["strategy_id"]
    original=call(client,"GET",strategy_path+f"/revisions/{payload['revision']}").json()["draft"]
    axes=[{"field":"units" if engine=="backtesting" else "margin","indicator_id":None,
           "values":[1,2] if engine=="backtesting" else [10000,20000]},
          {"field":"stop_loss_pct" if engine=="visual" else "entry_after","indicator_id":None,"values":[1,2]}]
    spec={"method":"grid","objective":"return_pct","min_trades":0,"axes":axes}
    if engine!="visual":
        for axis in axes: axis["value_type"]="int"
        spec.update(kind="python",optimizer="native" if engine=="backtesting" else "platform")
    job=call(client,"POST","/api/optimizations",status=202,json={"run":payload,"spec":spec}).json()
    path="/api/optimizations/"+job["id"]
    done=wait(client,path,timeout,done={"completed"},failures={"failed","cancelled"})
    require(done["processed_trials"]==done["total_trials"]==4,"Expected a 2×2 grid")
    report=call(client,"GET",path+"/report").json()
    candidate=next(t for t in reversed(report["trials"]) if t["run_id"])
    saved_path=path+f"/trials/{candidate['index']}/save"
    saved=call(client,"POST",saved_path,status=201,json={"expected_revision":payload["revision"]}).json()
    require(saved["revision"]==payload["revision"]+1,"Expected new strategy revision")
    require(call(client,"GET",strategy_path+f"/revisions/{payload['revision']}").json()["draft"]==original,
            "Original revision was modified")
    if engine!="visual":
        require(saved["draft"]["source"]==original["source"] and
                saved["draft"]["project_snapshot"]==original["project_snapshot"] and
                saved["draft"]["environment_image"]==original["environment_image"],"Python project snapshot changed")
        for axis,value in zip(axes,candidate["values"],strict=True):
            require(Decimal(saved["draft"]["parameters"][axis["field"]]["value"])==Decimal(value),"Saved Python value differs")
    require(client.post(saved_path,json={"expected_revision":payload["revision"]}).status_code==409,"Stale revision must be rejected")
    run=call(client,"POST","/api/backtests",status=202,json={**payload,"revision":saved["revision"]}).json()
    backtest="/api/backtests/"+run["id"]
    wait(client,backtest,timeout,done={"completed"},failures={"failed","cancelled"})
    full=call(client,"GET",backtest+"/report").json()
    require(full["metadata"]["run_id"]==candidate["run_id"] and full["metadata"]["input_id"]==report["input_id"],
            "Saved revision Backtest identity mismatch")
    require(Decimal(full["statistics"]["return_pct"])==Decimal(candidate["return_pct"]),"Saved revision return differs")
    latest=call(client,"POST",saved_path,status=201,json={"expected_revision":saved["revision"],"source_revision":payload["revision"]}).json()
    require(latest["revision"]==saved["revision"]+1 and latest["draft"]["research_origin"]["source_revision"]==payload["revision"],
            "Old revision candidate provenance mismatch")
    require(call(client,"GET",strategy_path+f"/revisions/{saved['revision']}").json()["draft"]==saved["draft"],
            "Intermediate revision changed")
    require(call(client,"GET",backtest).json()["strategy_context"]["signal_timeframe"]==original.get("signal_timeframe",original.get("definition",{}).get("signal_timeframe")),
            "History timeframe mismatch")
    print(f"PASS: {engine} 2x2 heatmap data; saved v{saved['revision']}; old source saved explicitly; original unchanged; ordinary Backtest identical",flush=True)


def acceptance(client, *, exchange, day, timeout, repeat=False, name=None, optimize=False, native_optimize=False, holdout=False, walk_forward=False, save_candidate=False, replay=False, parallel_workers=1, scenario_optimize=False, tpe_optimize=False, research_optimize=False):
    name = name or PREFIX + uuid4().hex[:8]
    root = PROJECTS + "/" + name
    wait_for_services(client,min(timeout,60),require_replay=replay)
    if parallel_workers>1:
        caps=call(client,"GET","/api/strategies/capabilities").json()
        require(caps["python_parallel_limit"]>=parallel_workers,"Increase STRATEGY_MAX_PARALLEL in Compose first")
    print("PASS: backend, PostgreSQL, project service and broker availability", flush=True)
    print(f"Acceptance project (retained): {name}", flush=True)

    call(client,"POST",PROJECTS,status=202,json={"name":name,"python":"3.12",
                                               "dependencies":["backtesting==0.6.6" if native_optimize or holdout or walk_forward or save_candidate or scenario_optimize or tpe_optimize or research_optimize else "backtesting>=0.6.5,<0.7"]})
    wait(client,root,timeout,done={"ready"},failures={"failed","outdated"})
    call(client,"POST",root+"/packages",status=202,json={"action":"add","package":"pytest>=8,<10","group":"dev"})
    project=wait(client,root,timeout,done={"ready"},failures={"failed","outdated"})
    inventory=call(client,"GET",root+"/environment").json()
    installed={p["name"]:p for p in inventory["packages"]}
    require(all(installed.get(p,{}).get("status")=="installed" for p in ("backtesting","pytest")), "Runtime or Dev dependency not installed")
    print("PASS: uv lock, runtime and Dev installation", flush=True)
    for filename,content in FILES.items():
        project_file(client,root,filename,content)
    print("PASS: project file API with revision checks", flush=True)

    binary=call(client,"GET",root+"/archive").content
    contents=unpack(binary)
    require(sha256(contents["uv.lock"]).hexdigest()==project["lock_sha"], "ZIP lock hash differs")
    for filename,content in FILES.items():
        require(contents[filename]==content.encode(), "ZIP file differs: "+filename)
    duplicate=client.post(PROJECTS+"/import",content=binary,headers={"Content-Type":"application/zip"})
    require(duplicate.status_code==409, "ZIP must not overwrite existing project")
    require(call(client,"GET",root).json()["lock_sha"]==project["lock_sha"], "Existing project changed on duplicate import")
    print("PASS: ZIP download, exact lock and duplicate-import protection", flush=True)

    for engine,module in (("sdk","sdk_strategy"),("backtesting","native_strategy")):
        print(f"Checking {engine}...",flush=True)
        started=call(client,"POST",root+"/check",status=202,json={"module":module,"class_name":"MyStrategy","engine":engine}).json()
        checked=wait(client,root+"/checks",timeout,done={"completed"},failures={"failed"},job_id=started["id"])
        require(checked["phase"]=="check" and checked.get("engine","sdk")==engine, "Wrong engine check")
        snapshot=checked["snapshot"]
        started=call(client,"POST",root+"/test",status=202,json={"snapshot":snapshot}).json()
        tested=wait(client,root+"/checks",timeout,done={"completed"},failures={"failed"},job_id=started["id"])
        require(tested["phase"]=="test" and tested["snapshot"]==snapshot, "Wrong tested snapshot")
        strategy=call(client,"POST",root+"/connect",status=201,json={"snapshot":snapshot,"signal_timeframe":"5m"}).json()
        draft=call(client,"GET","/api/strategies/"+strategy["id"]).json()["draft"]
        require(draft["project_snapshot"]==snapshot and draft.get("engine","sdk")==engine and draft["environment_image"]==tested["image_id"], "Connected revision differs")
        print(f"PASS: {engine} check, pytest and immutable connection",flush=True)
        payload=scenario(exchange,day,strategy)
        report=run_backtest(client,payload,engine,snapshot,tested["image_id"],timeout)
        if repeat:
            again=run_backtest(client,payload,engine,snapshot,tested["image_id"],timeout)
            require(report==again, "Repeated report differs for "+engine)
            print(f"PASS: {engine} identical repeated report",flush=True)
        if replay:
            run_project_replay(client,payload,engine,tested["image_id"],report)
        if optimize or parallel_workers>1:
            run_optimization(client,payload,engine,timeout,repeat,parallel_workers=parallel_workers)
        if native_optimize and engine=="backtesting":
            run_optimization(client,payload,engine,timeout,repeat,native=True)
        if holdout:
            run_holdout(client,payload,engine,timeout,repeat)
        if walk_forward:
            run_walk_forward(client,payload,engine,timeout,repeat)
        if save_candidate:
            run_saved_candidate(client,payload,engine,timeout)
        if tpe_optimize:
            run_tpe_optimization(client,payload,engine,timeout,parallel_workers)
        if research_optimize:
            run_research_validation(client,payload,engine,timeout,parallel_workers)
        if scenario_optimize:
            run_scenario_optimization(client,payload,engine,timeout)
    rule={"conditions":[{"left":{"kind":"price","field":"close"},"operator":"gt",
                         "right":{"kind":"constant","value":0}}]}
    visual=call(client,"POST","/api/strategies",status=201,json={"kind":"visual","definition":{
        "name":name+" · visual","signal_timeframe":"5m","long_entry":rule,"long_exit":rule,
        "risk":{"margin":"10000","leverage":1}}}).json()
    run_backtest(client,scenario(exchange,day,visual),"visual",None,None,timeout)
    if holdout:
        run_holdout(client,scenario(exchange,day,visual),"visual",timeout,repeat)
    if walk_forward:
        run_walk_forward(client,scenario(exchange,day,visual),"visual",timeout,repeat)
    if save_candidate:
        run_saved_candidate(client,scenario(exchange,day,visual),"visual",timeout)
    if tpe_optimize:
        run_tpe_optimization(client,scenario(exchange,day,visual),"visual",timeout)
    if research_optimize:
        run_research_validation(client,scenario(exchange,day,visual),"visual",timeout)
    if scenario_optimize:
        run_scenario_optimization(client,scenario(exchange,day,visual),"visual",timeout)
    print(f"PASS: API/Docker acceptance {name}, {exchange}, {day}; no real orders",flush=True)
    print("Keep the project name for the separate ZIP restore check.",flush=True)
    return name


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--exchange",choices=("moex","bybit"),default="moex")
    parser.add_argument("--date",type=date.fromisoformat,default=date(2025,12,1))
    parser.add_argument("--port",type=int,default=8000,help="Local backend port (inside Docker: 8000)")
    parser.add_argument("--timeout",type=float,default=1800,help="Maximum seconds per operation")
    parser.add_argument("--repeat",action="store_true",help="Repeat each backtest and compare complete reports")
    parser.add_argument("--optimize",action="store_true",help="Also sweep numeric SDK and native project parameters")
    parser.add_argument("--parallel-workers",type=int,choices=range(1,9),default=1,help="Compare platform trials with sequential results and verify checkpoints")
    parser.add_argument("--research-optimize",action="store_true",help="Verify TPE/Pareto IS/OOS and Walk-Forward, with CSV/XLSX")
    parser.add_argument("--tpe-optimize",action="store_true",help="Verify deterministic Optuna TPE, Pareto and exact candidate Backtest")
    parser.add_argument("--scenario-optimize",action="store_true",help="Verify platform signal-frame and scenario fee axes, exact replay and saved origin")
    parser.add_argument("--native-optimize",action="store_true",help="Also call native Backtest.optimize() and verify its selected candidate")
    parser.add_argument("--holdout",action="store_true",help="Verify independent In-Sample / Out-of-Sample segments for all engines")
    parser.add_argument("--walk-forward",action="store_true",help="Verify two Walk-Forward windows and exact segment replays for all engines")
    parser.add_argument("--save-candidate",action="store_true",help="Verify two-axis grid, immutable candidate revision and ordinary Backtest for all engines")
    parser.add_argument("--replay",action="store_true",help="Verify published SDK project Replay and native rejection")
    args=parser.parse_args()
    if not 1<=args.port<=65535 or not 1<=args.timeout<=3600 or args.date>=datetime.now(UTC).date():
        parser.error("Choose valid port, timeout and a completed UTC day")
    if args.save_candidate and args.scenario_optimize:
        parser.error("Choose either --save-candidate or --scenario-optimize; both save a new revision")
    with httpx.Client(base_url=f"http://127.0.0.1:{args.port}",timeout=45,trust_env=False) as client:
        acceptance(client,exchange=args.exchange,day=args.date,timeout=args.timeout,repeat=args.repeat,optimize=args.optimize,native_optimize=args.native_optimize,holdout=args.holdout,walk_forward=args.walk_forward,save_candidate=args.save_candidate,replay=args.replay,parallel_workers=args.parallel_workers,scenario_optimize=args.scenario_optimize,tpe_optimize=args.tpe_optimize,research_optimize=args.research_optimize)


if __name__=="__main__":
    main()
