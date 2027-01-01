"""Portable archive acceptance using two independent on-disk catalogs."""
import asyncio
import io
import json
from datetime import timedelta
from types import SimpleNamespace
from zipfile import ZIP_DEFLATED, ZipFile

import httpx
import pytest
from fastapi import FastAPI
from test_archive_downloads import START, request, setup
from test_archive_quality import candle

from app.market_data.archive import DayKey
from app.market_data.archive_inventory import InventoryService
from app.market_data.archive_jobs import JobConflict
from app.market_data.archive_quality import CalendarBatch, CalendarDay, CalendarStore
from app.market_data.dataset_http import router
from app.market_data.datasets import DatasetReader, DatasetStore, identity

ROOT = "/api/market/archive/datasets"


def client_for(store, archive):
    app = FastAPI()
    app.include_router(router)
    app.state.market_archive = archive
    app.state.archive_downloads = SimpleNamespace(store=store)
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")


async def fixture(path, exchange):
    path.mkdir()
    engine, store, archive = await setup(path)
    body = request(exchange, count=2)
    a = DayKey(day=START, instrument=body.instrument)
    b = DayKey(day=START+timedelta(days=1), instrument=body.instrument)
    entry = await archive.publish(a, [candle(a, i, 100+i) for i in range(5)], source="fixture")
    await CalendarStore(engine).publish(CalendarBatch(entries=(CalendarDay(
        key=b, sessions=(), source="confirmed closure", confirmed=True),)))
    frozen = await DatasetStore(archive, store).create(body)
    return engine, store, archive, frozen, entry


def rewrite(data, change, compression=0):
    with ZipFile(io.BytesIO(data)) as z:
        records = {name: z.read(name) for name in z.namelist()}
    change(records)
    out = io.BytesIO()
    with ZipFile(out, "w", compression=compression) as z:
        for name, payload in records.items():
            z.writestr(name, payload)
    return out.getvalue()


@pytest.mark.parametrize("exchange", ["moex", "bybit"])
def test_portable_dataset(tmp_path, exchange):
    async def run():
        source, sstore, archive, frozen, entry = await fixture(tmp_path/"source", exchange)
        target_path = tmp_path/"target"
        target_path.mkdir()
        target, tstore, restored = await setup(target_path)
        try:
            async with client_for(sstore, archive) as src, client_for(tstore, restored) as dest:
                path = ROOT+"/"+frozen["id"]
                response = await src.get(path+"/export")
                assert response.status_code == 200, response.text
                assert "attachment" in response.headers["content-disposition"]
                data = response.content
                headers = {"Content-Type": "application/zip"}
                with ZipFile(io.BytesIO(data)) as z:
                    manifest = json.loads(z.read("manifest.json"))
                    assert manifest["dataset_id"] == frozen["id"]
                    assert z.read("blocks/"+entry.id+".parquet") == archive.path(entry.id).read_bytes()

                def tamper(records):
                    key = "blocks/"+entry.id+".parquet"
                    records[key] = b"x"+records[key][1:]

                def wrong_day(records):
                    m = json.loads(records["manifest.json"])
                    m["dataset"]["days"][0]["row_count"] += 1
                    m["dataset_id"] = identity(m["dataset"])
                    del m["bundle_sha256"]
                    m["bundle_sha256"] = identity(m)
                    records["manifest.json"] = json.dumps(m).encode()

                for bad in (b"not a zip", rewrite(data, tamper), rewrite(data, wrong_day),
                            rewrite(data, lambda r:r.update({"../../escape":b"x"})),
                            rewrite(data, lambda r:None, ZIP_DEFLATED)):
                    failed = await dest.post(ROOT+"/import", content=bad, headers=headers)
                    assert failed.status_code == 422, failed.text
                    assert (await dest.get(ROOT)).json() == []
                    assert list(restored.directory.glob("*.parquet")) == []
                assert (await dest.post(ROOT+"/import", content=data)).status_code == 415
                result = await dest.post(ROOT+"/import", content=data, headers=headers)
                assert result.status_code == 200, result.text
                assert result.json() == {"id": frozen["id"], "bundle_sha256": manifest["bundle_sha256"],
                    "dataset_created": True, "added_blocks": 1, "reused_blocks": 0,
                    "added_calendars": 1, "reused_calendars": 0, "days": 2, "row_count": 5}
                assert (await dest.get(path)).json() == (await src.get(path)).json()
                assert restored.path(entry.id).read_bytes() == archive.path(entry.id).read_bytes()
                duplicate = (await dest.post(ROOT+"/import", content=data, headers=headers)).json()
                assert duplicate["dataset_created"] is False
                assert duplicate["added_blocks"] == duplicate["added_calendars"] == 0
                assert duplicate["reused_blocks"] == duplicate["reused_calendars"] == 1
                reexport = await dest.get(path+"/export")
                assert reexport.status_code == 200, reexport.text
                with ZipFile(io.BytesIO(reexport.content)) as z:
                    assert json.loads(z.read("manifest.json")) == manifest
                a = DatasetReader(archive, frozen)
                b = DatasetReader(restored, await DatasetStore(restored, tstore).get(frozen["id"]))
                assert [rows async for rows in a.pages(a.start, a.end)] == [
                    rows async for rows in b.pages(b.start,b.end)]
                with pytest.raises(JobConflict, match="pinned"):
                    await InventoryService(restored,tstore).remove(entry.id)
                restored.path(entry.id).write_bytes(b"corrupt")
                assert (await dest.post(ROOT+"/import", content=data, headers=headers)).status_code == 409
                assert (await dest.get(path+"/export")).status_code == 409
                assert restored.path(entry.id).read_bytes() == b"corrupt"
                assert not list((restored.directory/".transfers").iterdir())
        finally:
            await source.dispose()
            await target.dispose()
    asyncio.run(run())
