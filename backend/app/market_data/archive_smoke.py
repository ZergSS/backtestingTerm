"""Local Docker acceptance of the archive volume and migrated PostgreSQL.

Uses a unique synthetic instrument and removes only its own block. Never
reads or deletes real archive data and makes no external network requests.
"""
import asyncio
from datetime import UTC, date, datetime, timedelta
import os
from pathlib import Path
from uuid import uuid4

from sqlalchemy.ext.asyncio import create_async_engine

from app.backtest.data import HistoricalDataset, InstrumentKey
from app.config import Settings
from app.market_data.archive import ArchiveStore, DayKey, blocks, validate_day
from app.models.market import Candle


async def run():
    directory = os.getenv("HISTORY_ARCHIVE_DIR")
    if not directory or not Path(directory).is_dir():
        raise RuntimeError("HISTORY_ARCHIVE_DIR must point to the mounted archive directory")
    key = DayKey(day=date(2025, 12, 1),
                 instrument=InstrumentKey(exchange="bybit", market="linear",
                                          symbol="TEST"+uuid4().hex.upper()+"USDT"))
    rows = tuple(Candle(open_time=key.start+timedelta(minutes=i),
                        close_time=key.start+timedelta(minutes=i+1),
                        open=100+i, high=101+i, low=99+i, close=100+i, volume=10)
                 for i in range(10))
    block_id = validate_day(key, rows, now=datetime.now(UTC)).id
    engine = create_async_engine(Settings().database_url)
    store = ArchiveStore(engine, directory)
    try:
        results = await asyncio.gather(
            store.publish(key, rows, source="synthetic acceptance"),
            store.publish(key, rows, source="synthetic acceptance"),
            return_exceptions=True)
        for result in results:
            if isinstance(result, BaseException):
                raise result
        a, b = results
        if a != b or a.id != block_id or a.coverage != "partial_grid":
            raise RuntimeError("Publication identity or coverage differs")
        print("PASS: archive volume and PostgreSQL, idempotent concurrent publication", flush=True)
        reopened = ArchiveStore(engine, directory)
        result = await reopened.read(block_id)
        before = HistoricalDataset.from_history(instrument=key.instrument, warmup_start=key.start,
                                                 start=key.start, end=key.end, candles=rows)
        after = HistoricalDataset.from_history(instrument=key.instrument, warmup_start=key.start,
                                                start=key.start, end=key.end, candles=result.candles)
        if result.candles != rows or before.dataset_id != after.dataset_id:
            raise RuntimeError("Archive round-trip changed the dataset")
        print(f"PASS: reopened {len(rows)} candles; dataset={after.dataset_id}; unobserved gaps not filled", flush=True)
    finally:
        try:
            # Remove exactly this synthetic identity. If the DB is not
            # reachable, keep the file rather than create a broken reference.
            async with engine.begin() as conn:
                await conn.execute(blocks.delete().where(blocks.c.id == block_id))
            store.path(block_id).unlink(missing_ok=True)
        finally:
            await engine.dispose()
    print("PASS: disposable archive acceptance; no exchange calls or real orders", flush=True)


if __name__ == "__main__":
    asyncio.run(run())
