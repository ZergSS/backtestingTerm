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
from app.strategies.models import PythonDraft,RunRequest,VisualDraft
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


async def await_status(store,key,states=("completed","failed","cancelled")):
    for _ in range(250):
        row=await store.get_run(key)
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

    async def test_python_saved_but_never_executed(self):
        source='raise RuntimeError("must never execute in backend")'
        draft=PythonDraft(kind="python",name="Code",source=source)
        row=await self.store.create(draft)
        self.assertEqual((await self.store.get(row["id"]))["draft"]["source"],source)
        with self.assertRaisesRegex(Conflict,"isolated runner"):
            await self.store.enqueue(request(row["id"]))
        with self.assertRaises(ValidationError):
            PythonDraft(kind="python",name="Invalid",source="def broken(: pass")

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
            await store.archive(row["id"])
            self.assertEqual((await store.get(row["id"],1))["draft"]["definition"]["name"],"CI migration")
        finally:
            await service.stop()
            await engine.dispose()
