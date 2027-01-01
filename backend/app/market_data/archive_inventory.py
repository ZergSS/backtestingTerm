"""Paginated archive catalog and explicit, reference-aware block removal."""
import asyncio
import shutil

import sqlalchemy as sa

from app.market_data.archive import ArchiveNotFound, blocks
from app.market_data.archive_jobs import ACTIVE, JobConflict, days, jobs
from app.market_data.datasets import members


class InventoryService:
    def __init__(self, archive, downloads):
        self.archive = archive
        self.downloads = downloads
        self.engine = archive.catalog.engine

    async def inventory(self, limit=50, offset=0):
        group = (blocks.c.exchange, blocks.c.market, blocks.c.symbol, blocks.c.timeframe)
        totals = (sa.func.count().label("versions"),
                  sa.func.coalesce(sa.func.sum(blocks.c.file_bytes), 0).label("file_bytes"),
                  sa.func.coalesce(sa.func.sum(blocks.c.row_count), 0).label("stored_rows"))
        query = sa.select(*group, *totals,
                          sa.func.count(sa.distinct(blocks.c.day)).label("days"),
                          sa.func.min(blocks.c.day).label("first_day"),
                          sa.func.max(blocks.c.day).label("last_day")).group_by(*group)
        async with self.engine.connect() as conn:
            summary = dict((await conn.execute(sa.select(*totals).select_from(blocks))).mappings().one())
            rows = [dict(row) for row in (await conn.execute(
                query.order_by(*group).limit(limit).offset(offset))).mappings()]
        usage = await asyncio.to_thread(shutil.disk_usage, self.archive.directory)
        return {"summary": summary, "disk": {"total": usage.total, "free": usage.free},
                "instruments": rows}

    async def versions(self, instrument, start_day, end_day, limit=100, offset=0):
        refs = sa.select(sa.func.count()).select_from(days).where(
            days.c.block_id == blocks.c.id).scalar_subquery().label("references")
        pins = sa.select(sa.func.count()).select_from(members).where(
            members.c.block_id == blocks.c.id).scalar_subquery().label("dataset_references")
        query = sa.select(blocks, refs, pins).where(
            blocks.c.exchange == instrument.exchange.value,
            blocks.c.market == instrument.market,
            blocks.c.symbol == instrument.symbol,
            blocks.c.timeframe == "1m",
            blocks.c.day >= start_day, blocks.c.day < end_day,
        ).order_by(blocks.c.day.desc(), blocks.c.published_at.desc(), blocks.c.id)
        async with self.engine.connect() as conn:
            return [dict(row) for row in (await conn.execute(query.limit(limit).offset(offset))).mappings()]

    async def remove(self, block_id):
        async with self.archive.guard(block_id):
            async with self.downloads.mutation() as conn:
                row = (await conn.execute(sa.select(blocks).where(
                    blocks.c.id == block_id).with_for_update())).mappings().one_or_none()
                if row is None:
                    raise ArchiveNotFound("Archive block not published")
                if (await conn.execute(sa.select(days.c.job_id).where(
                        days.c.block_id == block_id).limit(1))).first():
                    raise JobConflict("Block is referenced by download history")
                if (await conn.execute(sa.select(members.c.dataset_id).where(
                        members.c.block_id == block_id).limit(1))).first():
                    raise JobConflict("Block is pinned by a frozen dataset")
                active = sa.select(jobs.c.id).where(
                    jobs.c.status.in_(ACTIVE), jobs.c.exchange == row["exchange"],
                    jobs.c.market == row["market"], jobs.c.symbol == row["symbol"],
                    jobs.c.timeframe == row["timeframe"],
                    jobs.c.start_day <= row["day"], jobs.c.end_day > row["day"]).limit(1)
                if (await conn.execute(active)).first():
                    raise JobConflict("Block belongs to an active download interval")
                await conn.execute(blocks.delete().where(blocks.c.id == block_id))
            # Catalog is the publication boundary. Failed unlink leaves an
            # unregistered orphan, not a catalog entry pointing to lost data.
            try:
                self.archive.path(block_id).unlink(missing_ok=True)
            except OSError:
                return {"id": block_id, "file_removed": False}
            return {"id": block_id, "file_removed": True}
