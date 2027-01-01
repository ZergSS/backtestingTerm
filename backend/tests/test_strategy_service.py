"""Portable service tests; optional migrated PostgreSQL integration in CI."""
import asyncio
from datetime import UTC,datetime,timedelta
from decimal import Decimal as D
import gzip
import json
import os
from tempfile import TemporaryDirectory
from unittest import IsolatedAsyncioTestCase,skipUnless
from threading import Event
from app.backtest.reporting import build_report, json_chunks, report_preview
from app.strategies.artifacts import pack_csv, pack_input

import httpx
from fastapi import FastAPI
from sqlalchemy.ext.asyncio import create_async_engine
from pydantic import ValidationError

from app.backtest.data import BacktestInput,HistoricalDataset
from app.backtest.runner import BacktestCancelled
from app.models.market import Candle
from app.strategies.http import router
from app.strategies.models import OptimizationRequest,PythonDraft,RunRequest,VisualDraft
from app.strategies.optimization import OptimizationSpec,ParameterAxis
from app.strategies.service import StrategyService
from app.strategies.store import StrategyStore,metadata,Conflict,QueueFull
from app.strategies.visual import VisualStrategyDefinition,run_visual

START=datetime(2025,12,1,tzinfo=UTC)
MIN=timedelta(minutes=1)


def visual(name="Sample"):
    return VisualDraft(kind="visual",definition=VisualStrategyDefinition.model_validate({
        "name":name,"signal_timeframe":"1m",
        "long_entry":{"conditions":[{"left":{"kind":"price","field":"close"},
                                    "operator":"cross_above","right":{"kind":"constant","value":100}}]},
        "long_exit":{"conditions":[{"left":{"kind":"price","field":"close"},
                                    "operator":"cross_below","right":{"kind":"constant","value":100}}]},
        "risk":{"margin":"10"},
    }))


def request(key,version=1):
    return RunRequest(strategy_id=key,revision=version,
        instrument={"exchange":"bybit","market":"linear","symbol":"BTCUSDT"},
        warmup_start=START,start=START,end=START+6*MIN,
        config={"balance":"1000","fee_rate":"0"})


async def prepare(body):
    rows=[Candle(open_time=START+i*MIN,close_time=START+(i+1)*MIN,open=p,
                 high=p+1,low=p-1,close=p,volume=1)
          for i,p in enumerate([99,101,103,98,97,96])]
    data=HistoricalDataset.from_history(instrument=body.instrument,warmup_start=body.warmup_start,
        start=body.start,end=body.end,candles=rows)
    return BacktestInput.from_config(data,body.config)


async def await_status(store,key,states=("completed","failed","cancelled"),*,kind="backtest"):
    for _ in range(250):
        row=await store.get_run(key,kind=kind)
        if row["status"] in states: return row
        await asyncio.sleep(.02)
    raise AssertionError(f"Run did not reach {states}: {row}")


class StoreServiceTests(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp=TemporaryDirectory()
        self.engine=create_async_engine("sqlite+aiosqlite:///"+self.temp.name+"/test.db")
        async with self.engine.begin() as conn:
            await conn.run_sync(metadata.create_all)
        self.store=StrategyStore(self.engine)
        self.service=StrategyService(self.store,prepare)

    async def asyncTearDown(self):
        await self.service.stop()
        await self.engine.dispose()
        self.temp.cleanup()

    async def test_two_year_period_including_warmup(self):
        payload=request("0"*32).model_dump()
        payload.update(warmup_start=datetime(2020,2,29,tzinfo=UTC),
                       start=datetime(2020,3,1,tzinfo=UTC),
                       end=datetime(2022,2,28,tzinfo=UTC))
        RunRequest.model_validate(payload)
        payload["end"]+=MIN
        with self.assertRaisesRegex(ValidationError,"24 calendar months"):
            RunRequest.model_validate(payload)

    async def test_streamed_artifacts_and_preview(self):
        data=await prepare(request("0"*32))
        result=run_visual(data,visual().definition)
        report=build_report(result)
        self.assertEqual(BacktestInput.model_validate_json(gzip.decompress(pack_input(data,Event()))),data)
        self.assertEqual(b"".join(json_chunks(report.payload())),report.to_json())
        from app.backtest.reporting import CSV_KINDS
        for kind in CSV_KINDS:
            self.assertEqual(gzip.decompress(pack_csv(report,kind,Event())),report.csv(kind))
        payload=report.payload()
        preview=report_preview(payload,max_points=3)
        self.assertLessEqual(len(preview["statistics"]["curve"]),3)
        self.assertEqual(preview["statistics"]["curve"][0],payload["statistics"]["curve"][0])
        self.assertEqual(preview["statistics"]["curve"][-1],payload["statistics"]["curve"][-1])
        self.assertEqual(preview["trades"],payload["trades"])
        self.assertEqual(preview["metadata"],payload["metadata"])

    async def test_version_immutable_archive_and_queue(self):
        one=await self.store.create(visual("old"))
        key=one["id"]
        two=await self.store.revise(key,1,visual("new"))
        self.assertEqual(two["revision"],2)
        old=await self.store.get(key,1)
        self.assertEqual(old["draft"]["definition"]["name"],"old")
        with self.assertRaises(Conflict): await self.store.revise(key,1,visual("stale"))
        row=await self.store.enqueue(request(key,1),capacity=1)
        with self.assertRaises(QueueFull): await self.store.enqueue(request(key,2),capacity=1)
        await self.store.request_cancel(row["id"])
        self.assertEqual((await self.store.get_run(row["id"]))["status"],"cancelled")
        await self.store.archive(key)
        self.assertEqual(await self.store.list_strategies(),[])
        self.assertEqual((await self.store.get(key,1))["draft"]["definition"]["name"],"old")
        with self.assertRaises(Conflict): await self.store.enqueue(request(key),capacity=1)

    async def test_archive_restore_and_permanent_delete(self):
        from app.strategies.store import NotFound
        row=await self.store.create(visual("To delete"))
        key=row["id"]
        await self.store.revise(key,1,visual("New version"))
        api=FastAPI(); api.state.strategy_service=self.service; api.include_router(router)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=api),base_url="http://test") as client:
            self.assertEqual((await client.delete(f"/api/strategies/{key}/permanent")).status_code,409)
            self.assertEqual((await client.delete(f"/api/strategies/{key}")).status_code,204)
            self.assertEqual((await client.get("/api/strategies")).json(),[])
            self.assertEqual((await client.get("/api/strategies?archived=true")).json()[0]["id"],key)
            self.assertEqual((await client.post(f"/api/strategies/{key}/restore")).status_code,204)
            self.assertFalse((await self.store.get(key))["archived"])
            self.service.start()
            job=await self.service.enqueue(request(key))
            self.assertEqual((await await_status(self.store,job["id"]))["status"],"completed")
            await self.store.artifact(job["id"],"report")
            self.assertEqual((await client.delete(f"/api/strategies/{key}")).status_code,204)
            self.assertEqual((await client.delete(f"/api/strategies/{key}/permanent")).status_code,204)
            self.assertEqual((await client.get(f"/api/strategies/{key}")).status_code,404)
            self.assertEqual((await client.get(f"/api/backtests/{job['id']}/report")).status_code,404)
        self.assertEqual(await self.store.list_runs(),[])
        with self.assertRaises(NotFound): await self.store.get(key,1)

    async def test_permanent_delete_refuses_active_runs(self):
        row=await self.store.create(visual())
        job=await self.store.enqueue(request(row["id"]))
        await self.store.archive(row["id"])
        with self.assertRaisesRegex(Conflict,"active"):
            await self.store.purge(row["id"])
        await self.store.request_cancel(job["id"])
        await self.store.purge(row["id"])
        self.assertEqual(await self.store.list_strategies(archived=True),[])

    async def test_python_saved_but_never_executed(self):
        source='raise RuntimeError("must never execute in backend")'
        draft=PythonDraft(kind="python",name="Code",source=source)
        row=await self.store.create(draft)
        self.assertEqual((await self.store.get(row["id"]))["draft"]["source"],source)
        with self.assertRaisesRegex(Conflict,"isolated runner"):
            await self.store.enqueue(request(row["id"]))
        with self.assertRaises(ValidationError):
            PythonDraft(kind="python",name="Invalid",source="def broken(: pass")

    async def test_python_syntax_diagnostic_is_parse_only_without_broker(self):
        api=FastAPI(); api.state.strategy_service=self.service; api.include_router(router)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=api),base_url="http://test") as client:
            response=await client.post("/api/strategies/python/validate",
                                       json={"source":"raise RuntimeError('must never execute')"})
            self.assertEqual(response.status_code,200)
            self.assertEqual(response.json(),{"valid":True,"diagnostics":[]})
            result=(await client.post("/api/strategies/python/validate",
                json={"source":"# header\ndef broken(: pass"})).json()
            self.assertFalse(result["valid"])
            self.assertEqual(result["diagnostics"][0]["line"],2)
            self.assertGreaterEqual(result["diagnostics"][0]["column"],1)
            self.assertEqual((await client.post("/api/strategies/python/validate",
                json={"source":"a"*65537})).status_code,422)

    async def test_python_queue_uses_immutable_revision_and_broker_only(self):
        from pathlib import Path
        from hashlib import sha256
        from unittest.mock import patch
        from app.backtest.data import StrategySpec
        from app.strategies.sdk import SignalStrategy, run_strategy
        from app.strategies.isolated.protocol import SandboxError
        original=PythonDraft(kind="python",name="Code",source="class Old: pass",
                             signal_timeframe="1m",require_full_coverage=True)
        row=await self.store.create(original)
        await self.store.revise(row["id"],1,PythonDraft(kind="python",name="New",
            source="class New: pass",signal_timeframe="5m"))
        self.service.broker_socket=Path(self.temp.name)/"runner.sock"
        self.service.python_available=lambda:True
        seen=[]
        def fixed_runner(inputs,source,**kwargs):
            seen.append((source,kwargs))
            return run_strategy(inputs,SignalStrategy,signal_timeframe=kwargs["signal_timeframe"],
                require_full_coverage=kwargs["require_full_coverage"],
                strategy_spec=StrategySpec.from_parameters("isolated-python","1",{
                    "source_sha256":sha256(source.encode()).hexdigest(),"image_id":"sha256:"+"a"*64}),
                cancelled=kwargs["cancelled"],progress=kwargs["progress"])
        api=FastAPI(); api.state.strategy_service=self.service; api.include_router(router)
        self.service.start()
        with patch("app.strategies.service.run_isolated",side_effect=fixed_runner):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=api),base_url="http://test") as client:
                self.assertEqual((await client.get("/api/strategies/capabilities")).json(),
                                 {"python_configured":True,"python_enabled":True,"python_replay_enabled":False,"python_parallel_limit":self.service.parallel_limit})
                response=await client.post("/api/backtests",json=request(row["id"]).model_dump(mode="json"))
                self.assertEqual(response.status_code,202)
                job=response.json()
                done=await await_status(self.store,job["id"])
                self.assertEqual(done["status"],"completed",done)
                result=(await client.get(f"/api/backtests/{job['id']}/report")).json()
                self.assertEqual(result["metadata"]["strategy_name"],"isolated-python")
                self.assertEqual(result["metadata"]["strategy_parameters"]["source_sha256"],
                                 sha256(original.source.encode()).hexdigest())
                self.assertEqual((await client.get(f"/api/backtests/{job['id']}/export/trades")).status_code,200)
        source,kwargs=seen[0]
        self.assertEqual(source,original.source)
        self.assertEqual(kwargs["broker_socket"],self.service.broker_socket)
        self.assertEqual(kwargs["signal_timeframe"].value,"1m")
        self.assertTrue(kwargs["require_full_coverage"])

    async def test_python_disabled_after_queue_fails_without_execution(self):
        from unittest.mock import patch
        row=await self.store.create(PythonDraft(kind="python",name="Code",source="raise RuntimeError()"))
        job=await self.store.enqueue(request(row["id"]),allow_python=True)
        with patch("app.strategies.service.run_isolated") as forbidden:
            self.service.start()
            done=await await_status(self.store,job["id"])
            self.assertEqual(done["status"],"failed")
            self.assertIn("broker unavailable",done["error"])
            forbidden.assert_not_called()
        with self.assertRaises(Conflict): await self.store.artifact(job["id"],"report")

    async def test_python_failure_and_cancellation_preserve_next_visual_job(self):
        from pathlib import Path
        from unittest.mock import patch
        from time import sleep
        from app.strategies.isolated.protocol import SandboxError
        self.service.broker_socket=Path(self.temp.name)/"runner.sock"
        self.service.python_available=lambda:True
        row=await self.store.create(PythonDraft(kind="python",name="Code",source="class Code: pass"))
        started=Event()
        def waiting_runner(inputs,source,**kwargs):
            started.set()
            while not kwargs["cancelled"](): sleep(.01)
            raise BacktestCancelled()
        self.service.start()
        with patch("app.strategies.service.run_isolated",side_effect=SandboxError("Strategy response time limit exceeded")):
            job=await self.service.enqueue(request(row["id"]))
            failed=await await_status(self.store,job["id"])
            self.assertEqual(failed["status"],"failed")
            self.assertIn("time limit",failed["error"])
            with self.assertRaises(Conflict): await self.store.artifact(job["id"],"report")
        with patch("app.strategies.service.run_isolated",side_effect=waiting_runner):
            job=await self.service.enqueue(request(row["id"]))
            self.assertTrue(await asyncio.to_thread(started.wait,3))
            await self.service.cancel(job["id"])
            self.assertEqual((await await_status(self.store,job["id"]))["status"],"cancelled")
            with self.assertRaises(Conflict): await self.store.artifact(job["id"],"report")
        visual_row=await self.store.create(visual())
        job=await self.service.enqueue(request(visual_row["id"]))
        self.assertEqual((await await_status(self.store,job["id"]))["status"],"completed")

    async def test_environment_manager_http_boundary(self):
        from pathlib import Path
        from unittest.mock import patch
        self.service.manager_socket=Path(self.temp.name)/"manager.sock"
        api=FastAPI();api.state.strategy_service=self.service;api.include_router(router)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=api),base_url="http://test") as client:
            with patch("app.strategies.http.manager_request",return_value={"job":None}) as manager:
                result=await client.get("/api/strategies/environments/build")
                self.assertEqual(result.json(),{"available":True,"job":None})
                result=await client.post("/api/strategies/environments/build",json={"name":"technical","preset":"technical"})
                self.assertEqual(result.status_code,202)
                self.assertEqual(manager.call_args.args[0],self.service.manager_socket)
                self.assertEqual(manager.call_args.args[1]["op"],"build")
                bad=await client.post("/api/strategies/environments/build",json={
                    "name":"oops","preset":"standard","docker_args":["--privileged"]})
                self.assertEqual(bad.status_code,422)

    async def test_python_environment_selected_by_revision_and_approved(self):
        from pathlib import Path
        from unittest.mock import patch
        from app.strategies.isolated.environment_registry import PythonEnvironment
        from app.strategies.isolated.environments import publish
        from app.strategies.sdk import SignalStrategy,run_strategy
        from app.backtest.data import StrategySpec
        directory=Path(self.temp.name)
        image="sha256:"+"b"*64
        self.service.broker_socket=directory/"runner.sock"
        self.service.python_available=lambda:True
        draft=PythonDraft(kind="python",name="Profile",source="class Example: pass",environment_image=image)
        row=await self.store.create(draft)
        req=request(row["id"])
        with self.assertRaisesRegex(Conflict,"environment"):
            await self.service.enqueue(req)
        profile=PythonEnvironment(name="technical",image_id=image,base_image_id="sha256:"+"a"*64,
            requirements=["numpy==2.2.6"],imports=["numpy"],packages={"numpy":"2.2.6"},created_at="2026-01-01")
        publish(directory,profile)
        api=FastAPI();api.state.strategy_service=self.service;api.include_router(router)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=api),base_url="http://test") as client:
            response=await client.get("/api/strategies/environments")
            self.assertEqual(response.json()[0]["image_id"],image)
        def run(inputs,source,**kwargs):
            self.assertEqual(kwargs["profile_image"],image)
            return run_strategy(inputs,SignalStrategy,signal_timeframe="1m",
                strategy_spec=StrategySpec.from_parameters("isolated-python","1",{"image_id":image}))
        self.service.start()
        with patch("app.strategies.service.run_isolated",side_effect=run):
            job=await self.service.enqueue(req)
            done=await await_status(self.store,job["id"])
            self.assertEqual(done["status"],"completed",done)
            self.assertEqual(done["summary"]["metadata"]["strategy_parameters"]["image_id"],image)

    async def test_python_30s_rejected_for_one_minute_history(self):
        row=await self.store.create(PythonDraft(kind="python",name="Code",source="class Code: pass",
                                               signal_timeframe="30s"))
        with self.assertRaisesRegex(Conflict,"30s"):
            await self.store.enqueue(request(row["id"]),allow_python=True)

    async def test_worker_report_input_and_exports(self):
        row=await self.store.create(visual())
        self.service.start()
        job=await self.service.enqueue(request(row["id"]))
        done=await await_status(self.store,job["id"])
        self.assertEqual(done["status"],"completed",done)
        self.assertEqual(done["processed_bars"],6)
        self.assertEqual(done["total_bars"],6)
        self.assertEqual(done["summary"]["execution"]["closed_execution_count"],1)
        data=BacktestInput.model_validate_json(gzip.decompress(await self.store.artifact(job["id"],"input")))
        report=json.loads(gzip.decompress(await self.store.artifact(job["id"],"report")))
        self.assertEqual(data.input_id,report["metadata"]["input_id"])
        self.assertEqual(len(report["trades"]),1)
        self.assertEqual(D(report["trades"][0]["entry"]),D(103))
        csv=gzip.decompress(await self.store.artifact(job["id"],"csv:trades")).decode("utf-8-sig")
        self.assertIn("net_pnl",csv)
        self.assertIn("-0.",csv) # Negative monetary Decimal is preserved, not escaped as formula.
        self.assertNotIn("'-0.",csv)
        self.assertNotIn("report_gzip",done)
        self.assertNotIn("curve",done["summary"]["statistics"])

    async def test_provider_failure_preserved_and_next_run_succeeds(self):
        from app.providers.bybit import BybitProvider

        async def unavailable(body):
            async with httpx.AsyncClient(
                base_url="https://api.bybit.com",
                transport=httpx.MockTransport(lambda r: httpx.Response(403, text="hidden")),
            ) as client:
                await BybitProvider(client)._get("/v5/market/kline", {})

        self.service.prepare=unavailable
        row=await self.store.create(visual())
        self.service.start()
        job=await self.service.enqueue(request(row["id"]))
        failed=await await_status(self.store,job["id"])
        self.assertEqual(failed["status"],"failed")
        self.assertEqual(failed["processed_bars"],0)
        self.assertEqual(failed["error"],"Bybit HTTP 403, endpoint=api.bybit.com/v5/market/kline")
        with self.assertRaises(Conflict):
            await self.store.artifact(job["id"],"report")
        self.service.prepare=prepare
        next_job=await self.service.enqueue(request(row["id"]))
        self.assertEqual((await await_status(self.store,next_job["id"]))["status"],"completed")

    async def test_cancel_preparing_and_recovery(self):
        started=asyncio.Event()
        async def slow(body):
            started.set()
            await asyncio.sleep(30)
        self.service.prepare=slow
        row=await self.store.create(visual())
        self.service.start()
        job=await self.service.enqueue(request(row["id"]))
        await asyncio.wait_for(started.wait(),3)
        await self.service.cancel(job["id"])
        done=await await_status(self.store,job["id"])
        self.assertEqual(done["status"],"cancelled")
        with self.assertRaises(Conflict): await self.store.artifact(job["id"],"report")
        await self.service.stop()
        job2=await self.store.enqueue(request(row["id"]))
        claimed=await self.store.claim()
        self.assertEqual(claimed["id"],job2["id"])
        await self.store.recover()
        self.assertEqual((await self.store.get_run(job2["id"]))["status"],"failed")

    async def test_http_end_to_end_and_validation(self):
        app=FastAPI()
        app.include_router(router)
        app.state.strategy_service=self.service
        self.service.start()
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url="http://test") as client:
            response=await client.post("/api/strategies",json=visual().model_dump(mode="json"))
            self.assertEqual(response.status_code,201,response.text)
            key=response.json()["id"]
            self.assertEqual((await client.get("/api/strategies")).json()[0]["id"],key)
            payload=request(key).model_dump(mode="json")
            response=await client.post("/api/backtests",json=payload)
            self.assertEqual(response.status_code,202,response.text)
            job=response.json()["id"]
            done=await await_status(self.store,job)
            self.assertEqual(done["status"],"completed",done)
            self.assertEqual((await client.get(f"/api/backtests/{job}/report")).json()["metadata"]["symbol"],"BTCUSDT")
            preview=(await client.get(f"/api/backtests/{job}/preview")).json()
            self.assertEqual(preview["metadata"]["sample_count"],7)
            self.assertEqual(len(preview["statistics"]["curve"]),7)
            response=await client.get(f"/api/backtests/{job}/export/equity")
            self.assertEqual(response.status_code,200)
            self.assertIn("attachment",response.headers["content-disposition"])
            self.assertEqual((await client.get("/api/backtests/unknown")).status_code,404)
            payload["end"]="2099-01-01T00:00:00Z"
            self.assertEqual((await client.post("/api/backtests",json=payload)).status_code,422)

    async def test_optimization_http_frozen_candidate_and_revision(self):
        calls=[]
        async def counted(body):
            calls.append(body)
            return await prepare(body)
        self.service.prepare=counted
        row=await self.store.create(visual("Original"))
        key=row["id"]
        body=OptimizationRequest(run=request(key),spec=OptimizationSpec(axes=(
            ParameterAxis(field="margin",values=(5,10,0)),)))
        app=FastAPI();app.state.strategy_service=self.service;app.include_router(router)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url="http://test") as client:
            response=await client.post("/api/optimizations",json=body.model_dump(mode="json"))
            self.assertEqual(response.status_code,202,response.text)
            job=response.json()["id"]
            self.assertEqual(response.json()["processed_trials"],0)
            self.assertEqual((await client.get(f"/api/optimizations/{job}/report")).status_code,409)
            self.assertEqual((await client.get(f"/api/backtests/{job}")).status_code,404)
            self.assertEqual((await client.post(f"/api/backtests/{job}/cancel")).status_code,404)
            self.assertEqual((await client.get("/api/backtests")).json(),[])
            await self.store.revise(key,1,visual("Changed"))
            self.service.start()
            done=await await_status(self.store,job,kind="optimization")
            self.assertEqual(done["status"],"completed",done)
            self.assertEqual(done["total_bars"],3)
            self.assertEqual(done["processed_bars"],3)
            self.assertEqual(done["summary"]["invalid_count"],1)
            result=(await client.get(f"/api/optimizations/{job}/report")).json()
            self.assertEqual(result["template"]["name"],"Original")
            self.assertEqual(len(result["ranking"]),2)
            self.assertEqual(result["trials"][2]["status"],"invalid")
            self.assertEqual((await client.get(f"/api/optimizations/{job}")).json()["processed_trials"],3)
            self.assertEqual((await client.get(f"/api/optimizations?strategy_id={key}")).json()[0]["id"],job)
            self.assertEqual((await client.get(f"/api/backtests/{job}/report")).status_code,404)
            self.assertEqual((await client.post(f"/api/optimizations/{job}/trials/2/backtest")).status_code,409)
            self.assertEqual((await client.post(f"/api/optimizations/{job}/trials/99/backtest")).status_code,404)
            self.assertEqual((await client.post(f"/api/optimizations/{job}/trials/0/save",json={"expected_revision":1})).status_code,409)
            # Use a non-default risk value; the old revision remains unchanged.
            candidate=result["trials"][0]
            picked=await client.post(f"/api/optimizations/{job}/trials/0/backtest")
            self.assertEqual(picked.status_code,202,picked.text)
            run_id=picked.json()["id"]
            full=await await_status(self.store,run_id)
            self.assertEqual(full["status"],"completed",full)
            self.assertEqual(full["revision"],1)
            self.assertEqual(full["selection"]["optimization_id"],job)
            report=(await client.get(f"/api/backtests/{run_id}/report")).json()
            self.assertEqual(report["metadata"]["run_id"],candidate["run_id"])
            self.assertEqual(report["metadata"]["input_id"],result["input_id"])
            self.assertEqual(D(report["metadata"]["strategy_parameters"]["risk"]["margin"]),D(5))
            self.assertEqual(D(report["statistics"]["return_pct"]),D(candidate["return_pct"]))
            self.assertEqual(len(calls),1)
            self.assertEqual((await client.get(f"/api/optimizations/{run_id}")).status_code,404)
            self.assertEqual((await client.get("/api/backtests")).json()[0]["id"],run_id)
            self.assertEqual((await client.get(f"/api/optimizations/{job}/export/input")).content,
                             (await client.get(f"/api/backtests/{run_id}/export/input")).content)
            self.assertEqual((await client.get(f"/api/optimizations/{job}/export/report")).json(),result)
            # After restart, durable result remains readable.
            await self.service.stop()
            self.assertEqual((await client.get(f"/api/optimizations/{job}/report")).json(),result)
            await self.store.archive(key)
            self.assertEqual((await client.post(f"/api/optimizations/{job}/trials/0/backtest")).status_code,409)
            await self.store.purge(key)
            self.assertEqual((await client.get(f"/api/optimizations/{job}")).status_code,404)

    async def test_save_visual_candidate_new_revision_and_normal_backtest(self):
        row=await self.store.create(visual())
        key=row["id"]
        body=OptimizationRequest(run=request(key),spec=OptimizationSpec(
            axes=(ParameterAxis(field="margin",values=(5,10,0)),),min_trades=0))
        app=FastAPI();app.state.strategy_service=self.service;app.include_router(router)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url="http://test") as client:
            response=await client.post("/api/optimizations",json=body.model_dump(mode="json"))
            path="/api/optimizations/"+response.json()["id"]
            self.service.start()
            finished=await await_status(self.store,response.json()["id"],kind="optimization")
            self.assertEqual(finished["status"],"completed",finished)
            report=(await client.get(path+"/report")).json()
            for index,status in ((2,409),(99,404)):
                self.assertEqual((await client.post(path+f"/trials/{index}/save",json={"expected_revision":1})).status_code,status)
            saved=await client.post(path+"/trials/0/save",json={"expected_revision":1})
            self.assertEqual(saved.status_code,201,saved.text)
            self.assertEqual(saved.json()["revision"],2)
            self.assertEqual(D(saved.json()["draft"]["definition"]["risk"]["margin"]),D(5))
            self.assertEqual((await self.store.get(key,1))["draft"],row["draft"])
            self.assertEqual((await client.post(path+"/trials/0/save",json={"expected_revision":1})).status_code,409)
            new=await self.service.enqueue(request(key,2))
            done=await await_status(self.store,new["id"])
            self.assertEqual(done["status"],"completed",done)
            self.assertEqual(done["summary"]["metadata"]["run_id"],report["trials"][0]["run_id"])
            # Source v1 can be saved on top of v2 only with explicit provenance.
            self.assertEqual((await client.post(path+"/trials/1/save",json={"expected_revision":2})).status_code,409)
            self.assertEqual((await client.post(path+"/trials/1/save",json={"expected_revision":2,"source_revision":2})).status_code,409)
            saved_again=await client.post(path+"/trials/1/save",json={"expected_revision":2,"source_revision":1})
            self.assertEqual(saved_again.status_code,201,saved_again.text)
            self.assertEqual(saved_again.json()["revision"],3)
            self.assertEqual(saved_again.json()["draft"]["research_origin"]["source_revision"],1)
            self.assertEqual((await self.store.get(key,2))["draft"],saved.json()["draft"])
            self.assertEqual((await client.post(path+"/trials/1/save",json={"expected_revision":2,"source_revision":1})).status_code,409)

    async def test_holdout_http_replays_only_frozen_segment(self):
        calls=[]
        async def counted(body):
            calls.append(body)
            return await prepare(body)
        self.service.prepare=counted
        row=await self.store.create(visual())
        body=OptimizationRequest(run=request(row["id"]),spec=OptimizationSpec(
            axes=(ParameterAxis(field="margin",values=(5,10)),),
            holdout_start=START+3*MIN,min_trades=0))
        app=FastAPI();app.state.strategy_service=self.service;app.include_router(router)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url="http://test") as client:
            response=await client.post("/api/optimizations",json=body.model_dump(mode="json"))
            self.assertEqual(response.status_code,202,response.text)
            job=response.json()["id"]
            self.service.start()
            done=await await_status(self.store,job,kind="optimization")
            self.assertEqual(done["status"],"completed",done)
            self.assertEqual(done["processed_bars"],3)
            path=f"/api/optimizations/{job}"
            result=(await client.get(path+"/report")).json()
            holdout=result["holdout"]
            best=result["ranking"][0]
            self.assertEqual(holdout["trial"]["index"],best)
            full=BacktestInput.model_validate_json((await client.get(path+"/export/input")).content)
            self.assertEqual(full.input_id,holdout["full_input_id"])
            self.assertEqual((await client.post(path+f"/trials/{1-best}/backtest?segment=holdout")).status_code,409)
            for segment,expected_id,expected_trial in (
                ("training",result["input_id"],result["trials"][best]),
                ("holdout",holdout["input_id"],holdout["trial"])):
                selected=await client.post(path+f"/trials/{best}/backtest?segment={segment}")
                self.assertEqual(selected.status_code,202,selected.text)
                key=selected.json()["id"]
                run=await await_status(self.store,key)
                self.assertEqual(run["status"],"completed",run)
                backtest=f"/api/backtests/{key}"
                report=(await client.get(backtest+"/report")).json()
                self.assertEqual(report["metadata"]["run_id"],expected_trial["run_id"])
                self.assertEqual(report["metadata"]["input_id"],expected_id)
                frozen=BacktestInput.model_validate_json((await client.get(backtest+"/export/input")).content)
                self.assertEqual(frozen.input_id,expected_id)
                if segment=="training":
                    self.assertEqual(frozen.dataset.end,START+3*MIN)
                else:
                    self.assertEqual(frozen.dataset.start,START+3*MIN)
                self.assertEqual(datetime.fromisoformat(run["request"]["end"]),datetime.fromisoformat(report["metadata"]["end"]))
            self.assertEqual(len(calls),1)

    async def test_walk_forward_http_replays_window_train_and_holdout(self):
        from app.strategies.optimization import WalkForwardSpec
        calls=[]
        async def counted(body):
            calls.append(body)
            return await prepare(body)
        self.service.prepare=counted
        row=await self.store.create(visual())
        body=OptimizationRequest(run=request(row["id"]),spec=OptimizationSpec(
            axes=(ParameterAxis(field="margin",values=(5,10)),),
            walk_forward=WalkForwardSpec(train_minutes=2,test_minutes=2),min_trades=0))
        app=FastAPI();app.state.strategy_service=self.service;app.include_router(router)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url="http://test") as client:
            response=await client.post("/api/optimizations",json=body.model_dump(mode="json"))
            self.assertEqual(response.status_code,202,response.text)
            job=response.json()["id"]
            self.service.start()
            done=await await_status(self.store,job,kind="optimization")
            self.assertEqual(done["status"],"completed",done)
            self.assertEqual(done["processed_bars"],6)
            self.assertEqual(done["summary"]["walk_forward"]["window_count"],2)
            path=f"/api/optimizations/{job}"
            result=(await client.get(path+"/report")).json()
            full=BacktestInput.model_validate_json((await client.get(path+"/export/input")).content)
            self.assertEqual(full.input_id,result["input_id"])
            analytics=result["walk_forward_result"]["analytics"]
            self.assertEqual(analytics["curve_status"],"complete")
            for kind in ("walk-forward","oos-curve","walk-forward-summary"):
                export=await client.get(path+"/export/"+kind)
                self.assertEqual(export.status_code,200)
                self.assertIn("text/csv",export.headers["content-type"])
                self.assertTrue(export.content.startswith(b"\xef\xbb\xbf"))
            self.assertEqual((await client.post(path+"/trials/0/backtest")).status_code,409)
            self.assertEqual((await client.post(path+"/trials/0/backtest?window=9")).status_code,404)
            for w in result["walk_forward_result"]["windows"]:
                best=w["ranking"][0]
                self.assertEqual((await client.post(path+f"/trials/{1-best}/backtest?window={w['index']}&segment=holdout")).status_code,409)
                for segment,expected_id,trial in (("training",w["input_id"],w["trials"][best]),
                    ("holdout",w["holdout"]["input_id"],w["holdout"]["trial"])):
                    picked=await client.post(path+f"/trials/{best}/backtest?window={w['index']}&segment={segment}")
                    self.assertEqual(picked.status_code,202,picked.text)
                    key=picked.json()["id"]
                    finished=await await_status(self.store,key)
                    self.assertEqual(finished["status"],"completed",finished)
                    report=(await client.get(f"/api/backtests/{key}/report")).json()
                    self.assertEqual(report["metadata"]["input_id"],expected_id)
                    self.assertEqual(report["metadata"]["run_id"],trial["run_id"])
            self.assertEqual(len(calls),1)
            self.assertEqual((await client.post(path+"/trials/0/save",json={"expected_revision":1})).status_code,409)
            self.assertEqual((await client.post(path+"/trials/0/save?window=9",json={"expected_revision":1})).status_code,404)
            saved=await client.post(path+"/trials/0/save?window=1",json={"expected_revision":1})
            self.assertEqual(saved.status_code,201,saved.text)
            self.assertEqual(saved.json()["revision"],2)

    async def test_optimization_shared_capacity_validation_and_queued_cancel(self):
        row=await self.store.create(visual())
        req=request(row["id"])
        spec=OptimizationSpec(axes=(ParameterAxis(field="margin",values=(5,10)),))
        body=OptimizationRequest(run=req,spec=spec)
        self.service.capacity=1
        job=await self.service.enqueue_optimization(body)
        with self.assertRaises(QueueFull):
            await self.service.enqueue(req)
        await self.store.archive(row["id"])
        with self.assertRaises(Conflict):
            await self.store.purge(row["id"])
        cancelled=await self.service.cancel(job["id"],kind="optimization")
        self.assertEqual(cancelled["status"],"cancelled")
        await self.store.restore(row["id"])
        with self.assertRaisesRegex(Conflict,"Unknown optimization target"):
            await self.service.enqueue_optimization(OptimizationRequest(run=req,spec=OptimizationSpec(
                axes=(ParameterAxis(indicator_id="missing",field="period",values=(5,)),))))
        py=await self.store.create(PythonDraft(kind="python",name="Python",source="pass"))
        with self.assertRaisesRegex(Conflict,"Python strategies require"):
            await self.service.enqueue_optimization(OptimizationRequest(run=request(py["id"]),spec=spec))
        self.assertEqual(len(await self.store.list_runs(kind="optimization")),1)

    async def test_running_optimization_cancel_and_recover(self):
        from unittest.mock import patch
        started=asyncio.Event()
        loop=asyncio.get_running_loop()
        row=await self.store.create(visual())
        body=OptimizationRequest(run=request(row["id"]),spec=OptimizationSpec(
            axes=(ParameterAxis(field="margin",values=(5,10)),)))
        def slow(*args,cancelled,progress,**kwargs):
            from time import sleep
            progress(1,2)
            loop.call_soon_threadsafe(started.set)
            while not cancelled(): sleep(.01)
            raise BacktestCancelled()
        with patch("app.strategies.service.optimize_visual",side_effect=slow):
            job=await self.service.enqueue_optimization(body)
            self.service.start()
            await asyncio.wait_for(started.wait(),3)
            await self.service.cancel(job["id"],kind="optimization")
            done=await await_status(self.store,job["id"],kind="optimization")
            self.assertEqual(done["status"],"cancelled")
            with self.assertRaises(Conflict):
                await self.service.optimization_result(job["id"])
        normal=await self.service.enqueue(body.run)
        self.assertEqual((await await_status(self.store,normal["id"]))["status"],"completed")
        await self.service.stop()
        queued=await self.store.enqueue(body.run,optimization=body.spec)
        self.assertEqual((await self.store.claim())["id"],queued["id"])
        await self.store.recover()
        self.assertEqual((await self.store.get_run(queued["id"],kind="optimization"))["status"],"failed")

    async def test_python_optimization_api_and_selected_immutable_candidate(self):
        from pathlib import Path
        from unittest.mock import patch
        from app.strategies.optimization import PythonOptimizationSpec,PythonParameterAxis
        from app.strategies.sdk import SignalStrategy,run_strategy
        from app.backtest.data import StrategySpec
        draft=PythonDraft(kind="python",name="Parameterized SDK",source="pass")
        row=await self.store.create(draft)
        spec=PythonOptimizationSpec(kind="python",axes=(PythonParameterAxis(field="period",
            value_type="int",values=(5,9)),),min_trades=0)
        body=OptimizationRequest(run=request(row["id"]),spec=spec)
        with self.assertRaisesRegex(Conflict,"isolated runner"):
            await self.service.enqueue_optimization(body)
        self.service.broker_socket=Path(self.temp.name)/"runner.sock"
        self.service.python_available=lambda:True
        seen=[]
        def runner(inputs,source,**kwargs):
            seen.append(kwargs["parameters"])
            return run_strategy(inputs,SignalStrategy,signal_timeframe=kwargs["signal_timeframe"],
                strategy_spec=StrategySpec.from_parameters("isolated-python","1",{"image_id":"sha256:"+"a"*64,"parameters":kwargs["parameters"]}),
                cancelled=kwargs["cancelled"])
        app=FastAPI();app.state.strategy_service=self.service;app.include_router(router)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url="http://test") as client:
            response=await client.post("/api/optimizations",json=body.model_dump(mode="json"))
            self.assertEqual(response.status_code,202,response.text)
            key=response.json()["id"]
            self.service.start()
            with patch("app.strategies.python_optimization.run_isolated",side_effect=runner),patch(
                    "app.strategies.service.run_isolated",side_effect=runner):
                result=await await_status(self.store,key,kind="optimization")
                self.assertEqual(result["status"],"completed",result)
                report=(await client.get(f"/api/optimizations/{key}/report")).json()
                self.assertEqual(report["kind"],"python")
                self.assertEqual(report["ranking"],[0,1])
                saved=await client.post(f"/api/optimizations/{key}/trials/1/save",json={"expected_revision":1})
                self.assertEqual(saved.status_code,201,saved.text)
                self.assertEqual(saved.json()["draft"]["parameters"],{"period":{"value_type":"int","value":"9"}})
                self.assertEqual((await self.store.get(row["id"],1))["draft"],row["draft"])
                ordinary=await self.service.enqueue(request(row["id"],2))
                done=await await_status(self.store,ordinary["id"])
                self.assertEqual(done["status"],"completed",done)
                self.assertEqual(done["summary"]["metadata"]["run_id"],report["trials"][1]["run_id"])
                selected=await client.post(f"/api/optimizations/{key}/trials/1/backtest")
                self.assertEqual(selected.status_code,202,selected.text)
                done=await await_status(self.store,selected.json()["id"])
                self.assertEqual(done["status"],"completed",done)
                self.assertEqual(done["revision"],1)
                self.assertEqual(done["summary"]["metadata"]["run_id"],report["trials"][1]["run_id"])
                self.assertEqual(done["summary"]["metadata"]["input_id"],report["input_id"])
                self.assertEqual(done["strategy_context"]["parameters"],{"period":{"value_type":"int","value":"9"}})
                self.assertEqual(done["strategy_context"]["signal_timeframe"],draft.signal_timeframe)
                history=(await client.get("/api/backtests")).json()
                self.assertTrue(any(r["id"]==done["id"] and r["strategy_context"]==done["strategy_context"] for r in history))
                self.assertEqual(seen,[{"period":5},{"period":9},{"period":9},{"period":9}])
                # The identity alone cannot detect nondeterministic economics.
                from app.strategies.service import make_artifacts
                def changed(result,event):
                    summary,packed,exports=make_artifacts(result,event)
                    summary["statistics"]["return_pct"]="123"
                    return summary,packed,exports
                with patch("app.strategies.service.make_artifacts",side_effect=changed):
                    mismatch=await client.post(f"/api/optimizations/{key}/trials/1/backtest")
                    self.assertEqual(mismatch.status_code,202)
                    failed=await await_status(self.store,mismatch.json()["id"])
                    self.assertEqual(failed["status"],"failed",failed)
                    self.assertIn("Candidate result differs for return_pct",failed["error"])
                    self.assertEqual((await client.get(f"/api/backtests/{failed['id']}/report")).status_code,409)

    async def test_cooperative_cancel_never_returns_partial_run(self):
        data=await prepare(request("0"*32))
        with self.assertRaises(BacktestCancelled):
            run_visual(data,visual().definition,cancelled=lambda:True)


@skipUnless(os.getenv("WORKBENCH_TEST_POSTGRES")=="1","requires dedicated migrated PostgreSQL test DB")
class PostgreSQLMigrationTests(IsolatedAsyncioTestCase):
    async def test_migrated_database_roundtrip(self):
        from app.config import Settings
        engine=create_async_engine(Settings().database_url)
        store=StrategyStore(engine)
        service=StrategyService(store,prepare)
        service.start()
        try:
            row=await store.create(visual("CI migration"))
            job=await service.enqueue(request(row["id"]))
            done=await await_status(store,job["id"])
            self.assertEqual(done["status"],"completed",done)
            report=json.loads(gzip.decompress(await store.artifact(job["id"],"report")))
            self.assertEqual(report["metadata"]["processed_bars"],6)
            self.assertTrue(await store.artifact(job["id"],"csv:trades"))
            optimization=await service.enqueue_optimization(OptimizationRequest(
                run=request(row["id"]),spec=OptimizationSpec(
                    axes=(ParameterAxis(field="margin",values=(5,10)),))))
            optimized=await await_status(store,optimization["id"],kind="optimization")
            self.assertEqual(optimized["status"],"completed",optimized)
            result=await service.optimization_result(optimization["id"])
            candidate=await service.enqueue_candidate(optimization["id"],result.ranking[0])
            finished=await await_status(store,candidate["id"])
            self.assertEqual(finished["status"],"completed",finished)
            self.assertEqual(finished["summary"]["metadata"]["input_id"],result.input_id)
            await store.archive(row["id"])
            self.assertEqual((await store.get(row["id"],1))["draft"]["definition"]["name"],"CI migration")
        finally:
            await service.stop()
            await engine.dispose()
