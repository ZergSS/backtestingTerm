"""Quality classifications are explicit, conservative and independent of trading."""
import asyncio
import os
from datetime import date, timedelta

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy.ext.asyncio import create_async_engine

from app.backtest.data import InstrumentKey
from app.config import Settings
from app.market_data.archive import ArchiveStore, DayKey, blocks, metadata, validate_day
from app.market_data.archive_jobs import DownloadRequest, DownloadService, DownloadStore, days, jobs
from app.market_data.archive_quality import (
    CalendarBatch,
    CalendarDay,
    QualityRequest,
    QualityService,
    assess,
    calendars,
)
from app.market_data.quality_http import router
from app.models.market import Candle, Timeframe
from app.providers.base import CandleBatch, ProviderError
from app.providers.bybit import BybitProvider
from app.providers.moex import MoexProvider

START = date(2025, 12, 1)


def key(exchange="moex", day=START, symbol=None):
    return DayKey(day=day, instrument=InstrumentKey(
        exchange=exchange, market="shares" if exchange == "moex" else "linear",
        symbol=symbol or ("SBER" if exchange == "moex" else "BTCUSDT")))


def candle(k, minute=0, price=100):
    start = k.start+timedelta(minutes=minute)
    return Candle(open_time=start, close_time=start+timedelta(minutes=1),
                  open=price, high=price+1, low=price-1, close=price, volume=10)


def schedule(k, ranges, label="fixture"):
    return CalendarDay(key=k, sessions=tuple({"start": a, "end": b} for a,b in ranges),
                       source="operator supplied synthetic test calendar", label=label, confirmed=True)


def test_unknown_weekend_never_assumed_closed():
    k = key(day=date(2025, 12, 6))  # Saturday, not a calendar assertion
    block = validate_day(k, [candle(k, 400), candle(k, 402)])
    result = assess(k, block, include_intervals=True)
    assert result["calendar_basis"] == "unknown"
    assert result["observed_candles"] == 2 and result["unknown_minutes"] == 1438
    assert result["scheduled_closed_minutes"] == result["expected_missing_minutes"] == 0
    assert result["scheduled_coverage_pct"] is None
    assert all(r["kind"] == "unknown" for r in result["intervals"])


def test_confirmed_schedule_gap_break_and_conflicting_observation():
    k = key()
    block = validate_day(k, [candle(k, 10), candle(k, 12), candle(k, 17), candle(k, 20)])
    calendar = schedule(k, [(10, 13), (20, 22)])
    result = assess(k, block, calendar, include_intervals=True)
    assert result["scheduled_minutes"] == 5
    assert result["expected_missing_minutes"] == 2
    assert result["outside_schedule_minutes"] == 1
    assert result["calendar_conflict"]
    assert result["scheduled_closed_minutes"] == 1434
    assert result["unknown_minutes"] == 0
    assert result["scheduled_coverage_pct"] == 60
    assert result["observed_candles"]+result["scheduled_closed_minutes"]+result["expected_missing_minutes"] == 1440
    missing = [r for r in result["intervals"] if r["kind"] == "expected_missing"]
    assert [(r["start"], r["end"]) for r in missing] == [(11, 12), (21, 22)]


def test_confirmed_holiday_empty_and_nominal_bybit():
    k = key()
    result = assess(k, None, schedule(k, [], label="closed"))
    assert result["archive_status"] == "absent"
    assert result["scheduled_closed_minutes"] == 1440
    assert result["expected_missing_minutes"] == 0
    assert result["scheduled_coverage_pct"] is None
    k = key("bybit")
    result = assess(k, validate_day(k, [candle(k)]))
    assert result["calendar_basis"] == "nominal_continuous"
    assert result["expected_missing_minutes"] == 1439
    assert result["calendar_id"] is None
    corrupt = assess(k, None, integrity_error=True, block_id="a"*64)
    assert corrupt["archive_status"] == "corrupt"
    assert corrupt["observed_candles"] is None
    assert corrupt["unknown_minutes"] == 1440 and corrupt["expected_missing_minutes"] == 0


@pytest.mark.parametrize("ranges", [[(2, 1)], [(1, 4), (3, 5)], [(0, 1441)], [(-1, 1)]])
def test_bad_calendar_ranges(ranges):
    with pytest.raises(ValueError):
        schedule(key(), ranges)


def test_calendar_must_be_explicit_and_versioned():
    k = key()
    first = schedule(k, [(0, 5)])
    assert first.id == schedule(k, [(0, 5)]).id
    assert first.id != schedule(k, [(0, 6)]).id
    with pytest.raises(ValueError):
        CalendarDay(key=k, sessions=(), source="unconfirmed", confirmed=False)
    with pytest.raises(ValueError):
        CalendarBatch(entries=(first, first))
    with pytest.raises(ValueError):
        assess(k, None, schedule(key("bybit"), []))


async def setup(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path/'quality.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(metadata.create_all)
    return engine, ArchiveStore(engine, tmp_path/"archive")


def test_report_versions_empty_refresh_duplicates_and_corruption(tmp_path):
    async def run():
        engine, archive = await setup(tmp_path)
        try:
            k = key()
            quality = QualityService(archive)
            first = schedule(k, [(0, 10)])
            second = schedule(k, [(0, 20)])
            ids = await quality.calendars.publish(CalendarBatch(entries=(first,)))
            assert ids == [first.id]
            assert await quality.calendars.publish(CalendarBatch(entries=(first,))) == ids
            assert await quality.calendars.get(first.id) == first
            await quality.calendars.publish(CalendarBatch(entries=(second,)))
            store = DownloadStore(engine)
            body = DownloadRequest(instrument=k.instrument, start_day=k.day,
                                   end_day=k.day+timedelta(days=2), mode="refresh")
            job = await store.create(body)
            async def fetch(d):
                return CandleBatch([candle(d)], duplicate_count=2) if d.day == k.day else CandleBatch()
            await DownloadService(store, archive, fetch).execute(await store.claim())
            records = await store.results(job["id"])
            assert records[0]["duplicate_count"] == 2 and records[1]["duplicate_count"] == 0
            assert records[0]["observed_at"] is not None
            block_id = records[0]["block_id"]
            await store.create(body.model_copy(update={"mode": "missing"}))
            await DownloadService(store, archive, fetch).execute(await store.claim())
            # Reuse must not hide the latest raw provider duplicate observation.
            req = QualityRequest(instrument=k.instrument, start_day=k.day,
                                 end_day=k.day+timedelta(days=3), limit=2, include_intervals=True)
            data = await quality.report(req)
            assert data["page_days"] == 2 and data["next_offset"] == 2
            row = data["days"][0]
            assert row["calendar_id"] == second.id and row["expected_missing_minutes"] == 19
            assert row["last_observation"]["duplicate_count"] == 2
            assert data["days"][1]["last_observation"]["outcome"] == "empty"
            assert data["days"][1]["archive_status"] == "absent"
            assert data["page_summary"]["unknown_minutes"] == 1440
            pinned = await quality.block_report(block_id, first.id)
            assert pinned["expected_missing_minutes"] == 9
            page2 = await quality.report(req.model_copy(update={"offset": 2}))
            assert page2["page_days"] == 1 and page2["next_offset"] is None
            assert page2["days"][0]["last_observation"] is None
            archive.path(block_id).write_bytes(b"damaged")
            damaged = await quality.report(req)
            assert damaged["days"][0]["archive_status"] == "corrupt"
            assert damaged["page_summary"]["corrupt_days"] == 1
            assert damaged["days"][0]["unknown_minutes"] == 1440
        finally:
            await engine.dispose()
    asyncio.run(run())


@pytest.mark.parametrize("conflict", [False, True])
def test_bybit_raw_duplicate_handling(conflict):
    async def run():
        k = key("bybit")
        row1 = [str(int(k.start.timestamp()*1000)), "100", "110", "90", "100", "10", "20"]
        row2 = row1.copy()
        if conflict:
            row2[4] = "101"
        def responder(_):
            return httpx.Response(200, json={"retCode": 0, "result": {"list": [row1, row2]}})
        async with httpx.AsyncClient(base_url="https://api.bybit.com",
                                     transport=httpx.MockTransport(responder)) as client:
            provider = BybitProvider(client)
            if conflict:
                with pytest.raises(ProviderError, match="Conflicting duplicate"):
                    await provider.get_candles("linear", "BTCUSDT", Timeframe.M1, k.start, k.end)
            else:
                result = await provider.get_candles("linear", "BTCUSDT", Timeframe.M1, k.start, k.end)
                assert len(result) == 1 and result.duplicate_count == 1
    asyncio.run(run())


@pytest.mark.parametrize("conflict", [False, True])
def test_moex_raw_duplicate_handling(conflict):
    async def run():
        k = key()
        row1 = ["2025-12-01 10:00:00", "2025-12-01 10:00:59", 100,110,90,100,10]
        row2 = row1.copy()
        if conflict:
            row2[5] = 101
        def responder(r):
            rows = [row1, row2] if r.url.params["start"] == "0" else []
            return httpx.Response(200, json={"candles": {
                "columns": ["begin","end","open","high","low","close","volume"], "data": rows}})
        async with httpx.AsyncClient(base_url="https://iss.moex.com",
                                     transport=httpx.MockTransport(responder)) as client:
            provider = MoexProvider(client)
            if conflict:
                with pytest.raises(ProviderError, match="Conflicting duplicate"):
                    await provider.get_candles("shares", "SBER", Timeframe.M1, k.start, k.end)
            else:
                result = await provider.get_candles("shares", "SBER", Timeframe.M1, k.start, k.end)
                assert len(result) == 1 and result.duplicate_count == 1
    asyncio.run(run())


def test_api_quality_and_calendar(tmp_path):
    async def run():
        engine, archive = await setup(tmp_path)
        app = FastAPI()
        app.include_router(router)
        base = "/api/market/archive"
        k = key()
        request = QualityRequest(instrument=k.instrument, start_day=k.day, end_day=k.day+timedelta(days=1))
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                     base_url="http://test") as client:
            assert (await client.post(base+"/quality", json=request.model_dump(mode="json"))).status_code == 503
            app.state.market_archive = archive
            cal = schedule(k, [])
            batch = CalendarBatch(entries=(cal,))
            response = await client.post(base+"/calendars", json=batch.model_dump(mode="json"))
            assert response.status_code == 200 and response.json()["calendar_ids"] == [cal.id]
            assert (await client.get(base+"/calendars/"+cal.id)).status_code == 200
            report = (await client.post(base+"/quality", json=request.model_dump(mode="json"))).json()
            assert report["days"][0]["scheduled_closed_minutes"] == 1440
            saved = await archive.publish(k, [candle(k)], source="fixture")
            block = await client.get(base+"/quality/blocks/"+saved.id, params={"calendar_id": cal.id})
            assert block.status_code == 200 and block.json()["calendar_conflict"]
            assert (await client.get(base+"/quality/blocks/"+"a"*64)).status_code == 404
        await engine.dispose()
    asyncio.run(run())


@pytest.mark.skipif(os.getenv("WORKBENCH_TEST_POSTGRES") != "1",
                    reason="requires dedicated migrated PostgreSQL test DB")
def test_postgres_quality_calendar_and_observation(tmp_path):
    async def run():
        from uuid import uuid4
        engine = create_async_engine(Settings().database_url)
        k = key("bybit", symbol="TEST"+uuid4().hex.upper()+"USDT")
        job = None
        try:
            archive = ArchiveStore(engine, tmp_path)
            quality = QualityService(archive)
            cal = schedule(k, [(0, 2)])
            await quality.calendars.publish(CalendarBatch(entries=(cal,)))
            store = DownloadStore(engine)
            body = DownloadRequest(instrument=k.instrument, start_day=k.day,
                                   end_day=k.day+timedelta(days=1))
            job = await store.create(body)
            async def fetch(d):
                return CandleBatch([candle(d)], duplicate_count=1)
            await DownloadService(store, archive, fetch).execute(await store.claim())
            report = await quality.report(QualityRequest(instrument=k.instrument, start_day=k.day,
                                           end_day=k.day+timedelta(days=1)))
            assert report["days"][0]["last_observation"]["duplicate_count"] == 1
            assert report["days"][0]["expected_missing_minutes"] == 1
        finally:
            async with engine.begin() as conn:
                if job:
                    await conn.execute(days.delete().where(days.c.job_id == job["id"]))
                    await conn.execute(jobs.delete().where(jobs.c.id == job["id"]))
                await conn.execute(blocks.delete().where(blocks.c.symbol == k.instrument.symbol))
                await conn.execute(calendars.delete().where(calendars.c.symbol == k.instrument.symbol))
            await engine.dispose()
    asyncio.run(run())


def test_quality_smoke_reports_unknown_without_claiming_closed(capsys):
    from app.market_data import quality_smoke
    k = key()
    block = validate_day(k, [candle(k)])
    row = assess(k, block, include_intervals=True)
    row["last_observation"] = None
    from fastapi.encoders import jsonable_encoder
    def respond(r):
        if r.method == "POST":
            return httpx.Response(200, json=jsonable_encoder({"page_days": 1, "days": [row]}))
        return httpx.Response(200, json=jsonable_encoder(row))
    with httpx.Client(base_url="http://test", transport=httpx.MockTransport(respond)) as client:
        quality_smoke.check(client, "moex", START)
    assert "unknown=1439" in capsys.readouterr().out
