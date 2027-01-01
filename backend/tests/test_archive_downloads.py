"""Archive download queue, recovery, cancellation and HTTP contracts (offline)."""
import asyncio
import os
from datetime import date, timedelta
from types import SimpleNamespace

import httpx
import pytest
import sqlalchemy as sa
from fastapi import FastAPI
from sqlalchemy.ext.asyncio import create_async_engine

from app.backtest.data import InstrumentKey
from app.config import Settings
from app.market_data.archive import ArchiveStore, DayKey, blocks, metadata
from app.market_data.archive_http import router
from app.market_data.archive_jobs import (
    DownloadRequest,
    DownloadService,
    DownloadStore,
    JobConflict,
    LostClaim,
    days,
    jobs,
)
from app.models.market import Candle
from app.providers.base import ProviderError

START = date(2025, 12, 1)


def request(exchange="bybit", *, count=3, mode="missing", symbol=None):
    return DownloadRequest(instrument=InstrumentKey(
        exchange=exchange, market="linear" if exchange == "bybit" else "shares",
        symbol=symbol or ("BTCUSDT" if exchange == "bybit" else "SBER")),
        start_day=START, end_day=START+timedelta(days=count), mode=mode)


def candle(key, price=100):
    return Candle(open_time=key.start, close_time=key.start+timedelta(minutes=1),
                  open=price, high=price+1, low=price-1, close=price, volume=10)


async def setup(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path/'jobs.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(metadata.create_all)
    return engine, DownloadStore(engine), ArchiveStore(engine, tmp_path/"archive")


async def run_one(store, archive, fetch):
    row = await store.claim()
    assert row is not None
    await DownloadService(store, archive, fetch, retry_delay=0).execute(row)
    return await store.get(row["id"])


@pytest.mark.parametrize("exchange", ["bybit", "moex"])
def test_missing_refresh_and_empty_days(tmp_path, exchange):
    async def run():
        engine, store, archive = await setup(tmp_path)
        try:
            body = request(exchange)
            first_key = DayKey(day=START, instrument=body.instrument)
            first = await archive.publish(first_key, [candle(first_key)], source="fixture")
            called = []
            async def fetch(key):
                called.append(key.day)
                return [] if key.day == START+timedelta(days=2) else [candle(key, 101)]
            job = await store.create(body)
            assert job["processed_days"] == 0 and job["total_days"] == 3
            completed = await run_one(store, archive, fetch)
            assert completed["status"] == "completed"
            assert completed["processed_days"] == 3
            assert completed["fetched_days"] == completed["reused_days"] == completed["empty_days"] == 1
            assert completed["observed_candles"] == 2
            assert called == [START+timedelta(days=1), START+timedelta(days=2)]
            results = await store.results(job["id"])
            assert [r["outcome"] for r in results] == ["reused", "fetched", "empty"]
            assert results[0]["block_id"] == first.id and results[2]["block_id"] is None
            assert await archive.catalog.versions(DayKey(day=START+timedelta(days=2),
                                                         instrument=body.instrument)) == ()
            # Missing mode retries empty observations, skips only valid blocks.
            called.clear()
            await store.create(body)
            again = await run_one(store, archive, fetch)
            assert called == [START+timedelta(days=2)]
            assert again["reused_days"] == 2
            # Explicit refresh ignores existing archive and keeps old version.
            called.clear()
            refresh = await store.create(request(exchange, count=1, mode="refresh"))
            result = await run_one(store, archive, fetch)
            assert called == [START] and result["fetched_days"] == 1
            new = (await store.results(refresh["id"]))[0]["block_id"]
            assert new != first.id and (await archive.read(first.id)).candles[0].close == 100
            assert len(await archive.catalog.versions(first_key)) == 2
            assert len(await store.list()) == 3
        finally:
            await engine.dispose()
    asyncio.run(run())


def test_retry_failure_resume_from_checkpoint(tmp_path):
    async def run():
        engine, store, archive = await setup(tmp_path)
        try:
            job = await store.create(request())
            called = []
            async def failing(key):
                called.append(key.day)
                if key.day > START:
                    raise ProviderError("temporary exchange outage")
                return [candle(key)]
            failed = await run_one(store, archive, failing)
            assert failed["status"] == "failed" and failed["processed_days"] == 1
            assert failed["error"] == "temporary exchange outage"
            assert called == [START, START+timedelta(days=1), START+timedelta(days=1)]
            await store.resume(job["id"])
            called.clear()
            async def healthy(key):
                called.append(key.day)
                return [candle(key)]
            done = await run_one(store, archive, healthy)
            assert done["status"] == "completed" and done["fetched_days"] == 3
            assert called == [START+timedelta(days=1), START+timedelta(days=2)]
            assert len(await store.results(job["id"])) == 3
        finally:
            await engine.dispose()
    asyncio.run(run())


def test_cancel_inflight_and_resume(tmp_path):
    async def run():
        engine, store, archive = await setup(tmp_path)
        try:
            job = await store.create(request())
            row = await store.claim()
            started, stopped = asyncio.Event(), asyncio.Event()
            async def slow(key):
                started.set()
                try:
                    await asyncio.sleep(600)
                finally:
                    stopped.set()
            service = DownloadService(store, archive, slow, poll=.01)
            task = asyncio.create_task(service.execute(row))
            await asyncio.wait_for(started.wait(), 2)
            await store.cancel(job["id"])
            await asyncio.wait_for(task, 2)
            assert stopped.is_set()
            cancelled = await store.get(job["id"])
            assert cancelled["status"] == "cancelled" and cancelled["processed_days"] == 0
            assert await store.results(job["id"]) == []
            await store.resume(job["id"])
            async def fast(key):
                return [candle(key)]
            assert (await run_one(store, archive, fast))["processed_days"] == 3
        finally:
            await engine.dispose()
    asyncio.run(run())


def test_recovery_after_worker_stop_and_stale_claim(tmp_path):
    async def run():
        engine, store, archive = await setup(tmp_path)
        try:
            job = await store.create(request())
            started = asyncio.Event()
            async def slow(key):
                if key.day == START:
                    return [candle(key)]
                started.set()
                await asyncio.sleep(600)
            service = DownloadService(store, archive, slow, poll=.01)
            service.start()
            await asyncio.wait_for(started.wait(), 4)
            old = await store.claim()
            assert old is None
            async with engine.connect() as conn:
                owner = await conn.scalar(sa.select(jobs.c.owner).where(jobs.c.id == job["id"]))
            await service.stop()
            assert (await store.get(job["id"]))["processed_days"] == 1
            # New store/worker after a restart reads persistent cursor.
            store = DownloadStore(engine)
            await store.recover()
            row = await store.claim()
            assert row["next_day"] == START+timedelta(days=1) and row["owner"] != owner
            with pytest.raises(LostClaim):
                await store.checkpoint(job["id"], owner, row["next_day"], "empty", None, 0)
            called = []
            async def fast(key):
                called.append(key.day)
                return [candle(key)]
            await DownloadService(store, archive, fast).execute(row)
            assert (await store.get(job["id"]))["status"] == "completed"
            assert called == [START+timedelta(days=1), START+timedelta(days=2)]
        finally:
            await engine.dispose()
    asyncio.run(run())


def test_queue_bounds_and_request_validation(tmp_path):
    async def run():
        engine, store, _archive = await setup(tmp_path)
        try:
            for _ in range(4):
                row = await store.create(request())
            with pytest.raises(JobConflict):
                await store.create(request())
            assert (await store.cancel(row["id"]))["status"] == "cancelled"
            await store.create(request())
            with pytest.raises(JobConflict):
                await store.resume(row["id"])
        finally:
            await engine.dispose()
    asyncio.run(run())
    with pytest.raises(ValueError):
        request(count=732)
    with pytest.raises(ValueError):
        request(count=0)


def test_api_jobs_and_unconfigured(tmp_path):
    async def run():
        engine, store, _archive = await setup(tmp_path)
        app = FastAPI()
        app.include_router(router)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                     base_url="http://test") as client:
            root = "/api/market/archive/jobs"
            assert (await client.get(root)).status_code == 503
            signals = []
            app.state.archive_downloads = SimpleNamespace(store=store, notify=lambda: signals.append(True))
            bad = request().model_dump(mode="json")
            bad["end_day"] = bad["start_day"]
            assert (await client.post(root, json=bad)).status_code == 422
            created = await client.post(root, json=request().model_dump(mode="json"))
            assert created.status_code == 202
            path = root+"/"+created.json()["id"]
            assert (await client.get(path)).json()["status"] == "queued"
            assert (await client.get(root+"/missing")).status_code == 404
            assert (await client.get(path+"/days")).json() == []
            assert (await client.get(root)).json()[0]["total_days"] == 3
            assert (await client.post(path+"/resume")).status_code == 409
            assert (await client.post(path+"/cancel")).json()["status"] == "cancelled"
            assert (await client.post(path+"/resume")).status_code == 202
            assert len(signals) == 3
        await engine.dispose()
    asyncio.run(run())


@pytest.mark.skipif(os.getenv("WORKBENCH_TEST_POSTGRES") != "1",
                    reason="requires dedicated migrated PostgreSQL test DB")
def test_postgres_worker_lock_and_checkpoint(tmp_path):
    async def run():
        from uuid import uuid4
        engine = create_async_engine(Settings().database_url)
        store = DownloadStore(engine)
        archive = ArchiveStore(engine, tmp_path)
        job = None
        try:
            body = request(count=1, symbol="TEST"+uuid4().hex.upper()+"USDT")
            async with store.worker_lock() as guard:
                assert guard is not None
                async with DownloadStore(engine).worker_lock() as denied:
                    assert denied is None
                job = await store.create(body)
                await store.recover()
                row = await store.claim()
                assert row["id"] == job["id"]
                async def fetch(key):
                    return [candle(key)]
                await DownloadService(store, archive, fetch).execute(row, guard=guard)
                assert (await store.get(job["id"]))["status"] == "completed"
        finally:
            if job:
                async with engine.begin() as conn:
                    await conn.execute(days.delete().where(days.c.job_id == job["id"]))
                    await conn.execute(jobs.delete().where(jobs.c.id == job["id"]))
                    await conn.execute(blocks.delete().where(blocks.c.symbol == body.instrument.symbol))
            await engine.dispose()
    asyncio.run(run())


def test_corrupt_missing_block_fails_without_network(tmp_path):
    async def run():
        engine, store, archive = await setup(tmp_path)
        try:
            body = request(count=1)
            key = DayKey(day=START, instrument=body.instrument)
            entry = await archive.publish(key, [candle(key)], source="fixture")
            archive.path(entry.id).write_bytes(b"corrupt")
            await store.create(body)
            async def no_fetch(_):
                raise AssertionError("Corrupt archive must not invisibly fetch replacement")
            result = await run_one(store, archive, no_fetch)
            assert result["status"] == "failed"
            assert result["processed_days"] == 0
            assert "ArchiveIntegrityError" in result["error"]
        finally:
            await engine.dispose()
    asyncio.run(run())


def test_day_timeout_bounded_and_cancelled(tmp_path):
    async def run():
        engine, store, archive = await setup(tmp_path)
        try:
            job = await store.create(request(count=1))
            row = await store.claim()
            stopped = []
            async def slow(_):
                try:
                    await asyncio.sleep(600)
                finally:
                    stopped.append(True)
            service = DownloadService(store, archive, slow, day_timeout=.05, poll=.01, retry_delay=0)
            await asyncio.wait_for(service.execute(row), 2)
            result = await store.get(job["id"])
            assert result["status"] == "failed" and result["processed_days"] == 0
            assert "timed out" in result["error"] and len(stopped) == 2
        finally:
            await engine.dispose()
    asyncio.run(run())


def test_real_fetch_wiring_bypasses_cache(monkeypatch):
    from app import main
    calls = []
    class FakeClient:
        async def __aenter__(self):
            return self
        async def __aexit__(self, *_):
            pass
    class Provider:
        def __init__(self, client):
            assert isinstance(client, FakeClient)
        async def get_candles(self, *args):
            calls.append(args)
            return []
    monkeypatch.setattr(main, "bybit_client", lambda *_a, **_kw: FakeClient())
    monkeypatch.setattr(main, "moex_client_for_app", lambda *_a: FakeClient())
    monkeypatch.setattr(main, "BybitProvider", Provider)
    monkeypatch.setattr(main, "MoexProvider", Provider)
    for exchange in ("moex", "bybit"):
        key = DayKey(day=START, instrument=request(exchange).instrument)
        assert asyncio.run(main.fetch_archive_day(SimpleNamespace(), key)) == []
        assert calls[-1] == (key.instrument.market, key.instrument.symbol,
                             key.instrument.base_timeframe, key.start, key.end)


def test_download_smoke_checks_exact_reuse(monkeypatch, capsys):
    from app.market_data import download_smoke as smoke
    requests = []
    monkeypatch.setattr(smoke, "sleep", lambda _: None)
    root = smoke.ROOT
    def respond(r):
        import json
        if r.method == "POST":
            body = json.loads(r.content)
            requests.append(body)
            return httpx.Response(202, json={"id": str(len(requests))})
        reused = r.url.path.startswith(root+"/2")
        if r.url.path.endswith("/days"):
            return httpx.Response(200, json=[{"outcome": "reused" if reused else "fetched",
                                      "block_id": "a"*64, "row_count": 996}])
        return httpx.Response(200, json={"status": "completed", "processed_days": 1,
                              "total_days": 1, "reused_days": int(reused), "fetched_days": int(not reused)})
    with httpx.Client(base_url="http://test", transport=httpx.MockTransport(respond)) as client:
        smoke.check(client, "moex", START, 1)
    assert [r["mode"] for r in requests] == ["refresh", "missing"]
    assert "996 observed candles" in capsys.readouterr().out
