"""Release boundary checks, without fetching or writing real market history."""
import asyncio
import os
from datetime import date, timedelta
from uuid import uuid4

import pytest
import sqlalchemy as sa
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import create_async_engine
from test_archive_downloads import setup
from test_market_archive import candle

from app.cache.parquet import ParquetCache
from app.config import Settings
from app.market_data.archive import ArchiveStore, DayKey, blocks
from app.market_data.archive_inventory import InventoryService
from app.market_data.archive_jobs import DownloadRequest, DownloadStore, JobConflict
from app.market_data.archive_quality import CalendarBatch, CalendarDay, CalendarStore, calendars
from app.market_data.dataset_transfer import DatasetTransfer
from app.market_data.datasets import DatasetReader, DatasetStore, datasets, members
from app.models.market import Timeframe


def period(exchange, start, end, symbol=None):
    return DownloadRequest(instrument={
        "exchange": exchange, "market": "shares" if exchange == "moex" else "linear",
        "symbol": symbol or ("SBER" if exchange == "moex" else "BTCUSDT"),
    }, start_day=start, end_day=end)


@pytest.mark.parametrize("exchange", ["moex", "bybit"])
@pytest.mark.parametrize("begin,end", [
    (date(2023, 1, 1), date(2025, 1, 1)),
    (date(2024, 2, 29), date(2026, 2, 28)),
])
def test_archive_exact_two_calendar_year_boundary(exchange, begin, end):
    assert period(exchange, begin, end).end_day == end
    with pytest.raises(ValidationError, match="24 calendar months"):
        period(exchange, begin, end+timedelta(days=1))


def test_731_day_archive_round_trip(tmp_path):
    async def run():
        original, dest = tmp_path/"original", tmp_path/"restored"
        original.mkdir()
        dest.mkdir()
        engine, queue, archive = await setup(original)
        restored_engine, restored_queue, restored = await setup(dest)
        try:
            body = period("bybit", date(2023,1,1), date(2025,1,1))
            store = DatasetStore(archive, queue)
            job = await queue.create(body)
            assert job["total_days"] == 731
            # 731 distinct daily files, including leap day; deliberately sparse
            # observations, not synthetic proof of full trading-day coverage.
            for index in range(731):
                key = DayKey(day=body.start_day+timedelta(days=index), instrument=body.instrument)
                await archive.publish(key, [candle(key, 0, 100+index), candle(key, 1439, 101+index)],
                                      source="synthetic release fixture")
            frozen = await store.create(body)
            assert len(frozen["days"]) == 731
            assert (await store.list())[0]["partial_days"] == 731
            assert (await store.list())[0]["row_count"] == 1462
            path = tmp_path/"full-range.zip"
            transfer = DatasetTransfer(store)
            await transfer.export(frozen["id"], path)
            staging = restored.directory/"staging"
            staging.mkdir()
            result = await DatasetTransfer(DatasetStore(restored, restored_queue)).import_zip(path, staging)
            assert result["dataset_created"]
            assert result["added_blocks"] == result["days"] == 731
            assert result["row_count"] == 1462
            assert result["id"] == frozen["id"]
            # Cache maintenance is independent of the permanent volume.
            cache = ParquetCache(str(tmp_path/"transient"))
            cache.put(("fixture",), tuple([candle(DayKey(day=body.start_day, instrument=body.instrument))]))
            cache.clear()
            await restored_engine.dispose()
            reopened_engine = create_async_engine(f"sqlite+aiosqlite:///{dest/'jobs.db'}")
            try:
                reopened = ArchiveStore(reopened_engine, dest/"archive")
                reopened_store = DatasetStore(reopened, DownloadStore(reopened_engine))
                manifest = await reopened_store.get(frozen["id"])
                assert manifest == frozen
                reader = DatasetReader(reopened, manifest)
                monthly = await reader.aggregate(reader.start, reader.end, Timeframe.MONTH)
                assert len(monthly) == 24
                assert monthly[0].open == 100
                assert monthly[-1].close == 831
                observed = [row async for page in reader.pages(reader.start, reader.end) for row in page]
                assert len(observed) == 1462
                assert observed[0].open_time == reader.start
                assert observed[-1].close_time == reader.end
                with pytest.raises(ValueError, match="outside frozen dataset"):
                    reader.validate(body.instrument, reader.start-timedelta(minutes=1), reader.end)
                with pytest.raises(JobConflict, match="pinned"):
                    await InventoryService(reopened, reopened_store.downloads).remove(frozen["days"][0]["block_id"])
            finally:
                await reopened_engine.dispose()
        finally:
            await engine.dispose()
            await restored_engine.dispose()
    asyncio.run(run())


@pytest.mark.skipif(os.getenv("WORKBENCH_TEST_POSTGRES") != "1",
                    reason="requires dedicated migrated PostgreSQL test DB")
def test_postgres_import_pins_and_idempotency(tmp_path):
    async def run():
        disk = tmp_path/"source"
        disk.mkdir()
        source_engine, queue, archive = await setup(disk)
        engine = create_async_engine(Settings().database_url)
        body = period("bybit", date(2025,12,1), date(2025,12,3),
                      "TEST"+uuid4().hex.upper()+"USDT")
        target = ArchiveStore(engine, tmp_path/"pg_archive")
        dataset_id = None
        try:
            a = DayKey(day=body.start_day, instrument=body.instrument)
            b = DayKey(day=body.start_day+timedelta(days=1), instrument=body.instrument)
            entry = await archive.publish(a, [candle(a)], source="synthetic release fixture")
            await CalendarStore(source_engine).publish(CalendarBatch(entries=(CalendarDay(
                key=b, sessions=(), source="synthetic full closure", confirmed=True),)))
            source = DatasetStore(archive, queue)
            dataset_id = (await source.create(body))["id"]
            bundle = tmp_path/"data.zip"
            await DatasetTransfer(source).export(dataset_id, bundle)
            store = DatasetStore(target, DownloadStore(engine))
            transfer = DatasetTransfer(store)
            for i in range(2):
                staging = tmp_path/f"stage-{i}"
                staging.mkdir()
                result = await transfer.import_zip(bundle, staging)
                assert result["dataset_created"] == (i==0)
                assert result["added_blocks"] == result["added_calendars"] == (1 if i==0 else 0)
                assert result["id"] == dataset_id
            with pytest.raises(JobConflict, match="pinned"):
                await InventoryService(target, store.downloads).remove(entry.id)
            assert (await target.read(entry.id)).candles == (candle(a),)
        finally:
            # Only unique fixture records; do not truncate or delete other rows.
            if dataset_id is not None:
                async with engine.begin() as conn:
                    await conn.execute(members.delete().where(members.c.dataset_id == dataset_id))
                    await conn.execute(datasets.delete().where(datasets.c.id == dataset_id))
                    await conn.execute(calendars.delete().where(calendars.c.symbol == body.instrument.symbol))
                    await conn.execute(blocks.delete().where(blocks.c.symbol == body.instrument.symbol))
            await engine.dispose()
            await source_engine.dispose()
    asyncio.run(run())


def test_release_receipt_verification_is_read_only_and_detects_changes(tmp_path):
    import io
    import json
    from zipfile import ZipFile

    import httpx

    from app.market_data.release_acceptance import capture, verify

    refs = {"dataset_id": "a"*64, "backtest_ids": ["one", "two"], "optimization_id": "opt"}
    report = {"metadata": {"input_id": "fixture-input"}, "statistics": {"final_equity": "100"}}
    manifest = {"id": refs["dataset_id"], "instrument": {
        "exchange": "bybit", "market": "linear", "symbol": "BTCUSDT"},
        "start_day": "2025-12-01", "end_day": "2025-12-02", "days": [{"row_count": 1}]}
    chart = [{"open": 100}]
    packed = io.BytesIO()
    with ZipFile(packed, "w") as archive:
        archive.writestr("manifest.json", json.dumps({"dataset_id": refs["dataset_id"],
                                                       "bundle_sha256": "fixture-bundle"}))

    def handle(req):
        assert req.method == "GET"
        path = req.url.path
        if path.endswith("/export"):
            return httpx.Response(200, content=packed.getvalue())
        if path.endswith("/candles"):
            assert req.url.params["archive_dataset_id"] == refs["dataset_id"]
            return httpx.Response(200, json=chart)
        if path.startswith("/api/backtests/"):
            return httpx.Response(200, json=report)
        if path.startswith("/api/optimizations/"):
            return httpx.Response(200, json={"input_id": "fixture-input"})
        assert path.endswith(refs["dataset_id"])
        return httpx.Response(200, json=manifest)

    with httpx.Client(transport=httpx.MockTransport(handle), base_url="http://test") as client:
        record = capture(client, refs)
        receipt = tmp_path/"receipt.json"
        receipt.write_text(json.dumps({"format": 1, "records": [record]}))
        verify(client, receipt)
        chart[0]["open"] = 101
        with pytest.raises(RuntimeError, match="Persisted data or report differs"):
            verify(client, receipt)
