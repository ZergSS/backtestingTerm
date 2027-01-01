"""Archive manager catalog, reference protection and explicit deletion."""
import asyncio
from datetime import timedelta
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI
from test_archive_downloads import START, candle, request, run_one, setup

from app.market_data.archive import ArchiveNotFound, DayKey
from app.market_data.archive_http import router as jobs_router
from app.market_data.archive_inventory import InventoryService
from app.market_data.inventory_http import router


def test_inventory_and_protected_removal(tmp_path):
    async def run():
        engine, store, archive = await setup(tmp_path)
        try:
            body = request(count=1)
            key = DayKey(day=START, instrument=body.instrument)
            first = await archive.publish(key, [candle(key)], source="test")
            second = await archive.publish(key, [candle(key, 101)], source="test")
            app = FastAPI()
            app.include_router(router)
            app.include_router(jobs_router)
            app.state.market_archive = archive
            app.state.archive_downloads = SimpleNamespace(store=store, notify=lambda: None)
            prefix = "/api/market/archive"
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                         base_url="http://test") as client:
                result = (await client.get(prefix+"/inventory")).json()
                assert result["summary"]["versions"] == 2
                assert result["summary"]["stored_rows"] == 2
                assert result["summary"]["file_bytes"] == first.file_bytes+second.file_bytes
                assert result["instruments"][0]["days"] == 1
                assert result["disk"]["total"] >= result["disk"]["free"]
                query = {"exchange": "bybit", "market": "linear", "symbol": "btcusdt",
                             "start_day": str(START), "end_day": str(START+timedelta(days=1))}
                rows = (await client.get(prefix+"/blocks", params={**query, "limit": 1})).json()
                assert rows[0]["id"] == second.id and rows[0]["references"] == 0
                assert (await client.get(prefix+"/blocks", params={**query, "offset": 1})).json()[0]["id"] == first.id
                job = await store.create(body)
                assert (await client.delete(prefix+"/jobs/"+job["id"])).status_code == 409
                assert (await client.delete(prefix+"/blocks/"+first.id)).status_code == 409
                async def fetch(_):
                    raise AssertionError("existing archived block should be reused")
                await run_one(store, archive, fetch)
                assert (await client.delete(prefix+"/blocks/"+second.id)).status_code == 409
                rows = (await client.get(prefix+"/blocks", params=query)).json()
                assert rows[0]["references"] == 1
                assert (await client.delete(prefix+"/jobs/"+job["id"])).status_code == 204
                assert archive.path(second.id).exists()
                response = await client.delete(prefix+"/blocks/"+second.id)
                assert response.status_code == 200 and response.json()["file_removed"]
                assert not archive.path(second.id).exists()
                with pytest.raises(ArchiveNotFound):
                    await archive.read(second.id)
                assert (await archive.read(first.id)).candles[0].close == 100
                assert (await client.delete(prefix+"/blocks/"+second.id)).status_code == 404
                assert (await client.delete(prefix+"/blocks/not-an-id")).status_code == 422
                assert (await archive.publish(key, [candle(key, 101)], source="test")).id == second.id
                assert (await archive.read(second.id)).candles[0].close == 101
        finally:
            await engine.dispose()
    asyncio.run(run())


def test_removal_waits_for_content_lock(tmp_path):
    async def run():
        engine, store, archive = await setup(tmp_path)
        try:
            key = DayKey(day=START, instrument=request().instrument)
            block = await archive.publish(key, [candle(key)], source="test")
            async with archive.guard(block.id):
                task = asyncio.create_task(InventoryService(archive, store).remove(block.id))
                await asyncio.sleep(.075)
                assert not task.done()
                assert archive.path(block.id).exists()
            assert (await task)["file_removed"]
        finally:
            await engine.dispose()
    asyncio.run(run())
