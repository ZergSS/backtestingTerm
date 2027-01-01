"""Archive core: no external market requests or production database writes."""
import asyncio
from datetime import UTC, date, datetime, timedelta, timezone
import os

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import create_async_engine

from app.backtest.data import BacktestInput, HistoricalDataset, InstrumentKey
from app.trading import AccountConfig
from app.cache.parquet import ParquetCache
from app.config import Settings
from app.market_data.archive import (
    ArchiveIntegrityError, ArchiveNotFound, ArchiveStore, DayKey, blocks,
    metadata, validate_day,
)
from app.models.market import Candle

DAY = date(2025, 12, 1)


def key(exchange="bybit", day=DAY):
    return DayKey(day=day, instrument=InstrumentKey(
        exchange=exchange, market="linear" if exchange == "bybit" else "shares",
        symbol="BTCUSDT" if exchange == "bybit" else "SBER"))


def candle(k, minute=0, price=100):
    start = k.start + timedelta(minutes=minute)
    return Candle(open_time=start, close_time=start + timedelta(minutes=1),
                  open=price, high=price+1, low=price-1, close=price,
                  volume=10)


def test_utc_identity_and_observed_gaps():
    k = key()
    rows = (candle(k, 0), candle(k, 3), candle(k, 1439))
    block = validate_day(k, rows)
    assert block.coverage == "partial_grid"
    assert block.missing == ((k.start+timedelta(minutes=1), k.start+timedelta(minutes=3)),
                             (k.start+timedelta(minutes=4), k.end-timedelta(minutes=1)))
    local = timezone(timedelta(hours=3))
    shifted = tuple(r.model_copy(update={"open_time": r.open_time.astimezone(local),
                                         "close_time": r.close_time.astimezone(local)}) for r in rows)
    assert validate_day(k, shifted) == block
    assert validate_day(key("moex"), rows).id != block.id
    assert validate_day(k, (candle(k, 0, 101), *rows[1:])).id != block.id
    full = validate_day(k, (candle(k, m) for m in range(1440)))
    assert full.coverage == "full_grid" and not full.missing


@pytest.mark.parametrize("kind", ["empty", "duplicate", "unordered", "before", "after",
                                   "wrong_duration", "unaligned", "negative", "nan", "naive"])
def test_invalid_blocks(kind):
    k = key()
    row = candle(k)
    cases = {
        "empty": [], "duplicate": [row, row], "unordered": [candle(k, 1), row],
        "before": [candle(k, -1)], "after": [candle(k, 1440)],
        "wrong_duration": [row.model_copy(update={"close_time": row.close_time+timedelta(minutes=1)})],
        "unaligned": [row.model_copy(update={"open_time": row.open_time+timedelta(seconds=1),
                                             "close_time": row.close_time+timedelta(seconds=1)})],
        "negative": [row.model_copy(update={"low": -1})],
        "nan": [row.model_copy(update={"volume": float("nan")})],
        "naive": [row.model_copy(update={"open_time": row.open_time.replace(tzinfo=None)})],
    }
    with pytest.raises(ValueError):
        validate_day(k, cases[kind])


def test_reject_incomplete_day_and_unsupported_resolution():
    k = key()
    with pytest.raises(ValueError, match="completed UTC"):
        validate_day(k, [candle(k)], now=k.end-timedelta(seconds=1))
    with pytest.raises(ValueError, match="1m only"):
        DayKey(day=DAY, instrument=InstrumentKey(exchange="bybit", market="linear",
                                                symbol="BTCUSDT", base_timeframe="30s"))


async def sqlite(path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{path}")
    async with engine.begin() as conn:
        await conn.run_sync(metadata.create_all)
    return engine


def test_persistence_versions_and_cache_independence(tmp_path):
    async def run():
        db = tmp_path / "catalog.db"
        directory = tmp_path / "archive"
        k = key("moex")
        rows = [candle(k, 3), candle(k, 5)]
        engine = await sqlite(db)
        try:
            store = ArchiveStore(engine, directory)
            first = await store.publish(k, rows, source="fixture")
            assert first.coverage == "partial_grid"
            assert first == await store.publish(k, rows, source="another publisher")
            changed = await store.publish(k, [candle(k, 3, 101), rows[1]], source="revision")
            assert first.id != changed.id
            assert {r.id for r in await store.catalog.versions(k)} == {first.id, changed.id}
            cache = ParquetCache(str(tmp_path / "cache"))
            cache.put(("temporary",), tuple(rows))
            cache.clear()
            assert store.path(first.id).exists()
        finally:
            await engine.dispose()
        # A new database engine and store reopen durable data without a provider.
        engine = create_async_engine(f"sqlite+aiosqlite:///{db}")
        try:
            store = ArchiveStore(engine, directory)
            restored = await store.read(first.id)
            assert restored.candles == tuple(rows)
            before = HistoricalDataset.from_history(instrument=k.instrument, warmup_start=k.start,
                        start=k.start, end=k.end, candles=rows)
            after = HistoricalDataset.from_history(instrument=k.instrument, warmup_start=k.start,
                        start=k.start, end=k.end, candles=restored.candles)
            assert before.dataset_id == after.dataset_id
            config = AccountConfig()
            assert BacktestInput.from_config(before, config).input_id == BacktestInput.from_config(after, config).input_id
            assert (await store.read(changed.id)).candles[0].close == 101
        finally:
            await engine.dispose()
    asyncio.run(run())


def test_concurrent_publication_and_recovery_from_unregistered_file(tmp_path, monkeypatch):
    async def run():
        engine = await sqlite(tmp_path / "catalog.db")
        try:
            store = ArchiveStore(engine, tmp_path / "archive")
            k = key()
            rows = [candle(k)]
            block_id = validate_day(k, rows).id
            original = store.catalog.publish
            async def fail(_):
                raise RuntimeError("interrupted catalog transaction")
            monkeypatch.setattr(store.catalog, "publish", fail)
            with pytest.raises(RuntimeError, match="interrupted"):
                await store.publish(k, rows, source="fixture")
            assert store.path(block_id).exists()
            assert await store.catalog.versions(k) == ()
            with pytest.raises(ArchiveNotFound):
                await store.read(block_id)
            monkeypatch.setattr(store.catalog, "publish", original)
            first, second = await asyncio.gather(store.publish(k, rows, source="a"),
                                                  store.publish(k, rows, source="b"))
            assert first == second
            assert len(await store.catalog.versions(k)) == 1
            assert not list(store.directory.glob("*.tmp"))
            assert (await store.read(block_id)).candles == tuple(rows)
        finally:
            await engine.dispose()
    asyncio.run(run())


@pytest.mark.parametrize("damage", ["missing", "corrupt", "catalog"])
def test_integrity_failure_never_repairs_silently(tmp_path, damage):
    async def run():
        engine = await sqlite(tmp_path / "catalog.db")
        try:
            store = ArchiveStore(engine, tmp_path / "archive")
            k = key()
            rows = [candle(k)]
            entry = await store.publish(k, rows, source="fixture")
            path = store.path(entry.id)
            if damage == "missing":
                path.unlink()
            elif damage == "corrupt":
                path.write_bytes(b"bad")
            else:
                async with engine.begin() as conn:
                    await conn.execute(blocks.update().where(blocks.c.id == entry.id).values(row_count=2))
            with pytest.raises(ArchiveIntegrityError):
                await store.read(entry.id)
            with pytest.raises(ArchiveIntegrityError):
                await store.publish(k, rows, source="fixture")
            assert len(await store.catalog.versions(k)) == 1
            if damage == "missing":
                assert not path.exists()
            elif damage == "corrupt":
                assert path.read_bytes() == b"bad"
            with pytest.raises(ValueError, match="Invalid archive ID"):
                await store.read("../other")
        finally:
            await engine.dispose()
    asyncio.run(run())


@pytest.mark.skipif(os.getenv("WORKBENCH_TEST_POSTGRES") != "1",
                    reason="requires dedicated migrated PostgreSQL test DB")
def test_postgres_catalog(tmp_path):
    async def run():
        engine = create_async_engine(Settings().database_url)
        # Unique synthetic ticker: no production table truncation.
        from uuid import uuid4
        k = DayKey(day=DAY, instrument=InstrumentKey(exchange="bybit", market="linear",
                           symbol="TEST"+uuid4().hex.upper()+"USDT"))
        rows = [candle(k)]
        block_id = validate_day(k, rows).id
        try:
            store = ArchiveStore(engine, tmp_path)
            a, b = await asyncio.gather(store.publish(k, rows, source="ci"),
                                        store.publish(k, rows, source="ci"))
            assert a == b and a.id == block_id
            assert (await store.read(block_id)).candles == tuple(rows)
        finally:
            async with engine.begin() as conn:
                await conn.execute(blocks.delete().where(blocks.c.id == block_id))
            await engine.dispose()
    asyncio.run(run())

def test_docker_smoke_uses_and_cleans_only_fixture(tmp_path, monkeypatch, capsys):
    from app.market_data import archive_smoke
    async def run():
        db = tmp_path / "catalog.db"
        engine = await sqlite(db)
        directory = tmp_path / "archive"
        directory.mkdir()
        monkeypatch.setenv("HISTORY_ARCHIVE_DIR", str(directory))
        monkeypatch.setattr(archive_smoke, "create_async_engine", lambda _: engine)
        store = ArchiveStore(engine, directory)
        k = key()
        saved = await store.publish(k, [candle(k)], source="existing")
        await archive_smoke.run()
        # The smoke disposes its own engine, so reopen for verification.
        engine = create_async_engine(f"sqlite+aiosqlite:///{db}")
        try:
            reopened = ArchiveStore(engine, directory)
            assert (await reopened.read(saved.id)).candles == (candle(k),)
            assert tuple(reopened.directory.glob("*.parquet")) == (reopened.path(saved.id),)
            async with engine.connect() as conn:
                count = await conn.scalar(sa.select(sa.func.count()).select_from(blocks))
            assert count == 1
        finally:
            await engine.dispose()
    asyncio.run(run())
    assert "PASS: disposable archive acceptance" in capsys.readouterr().out
