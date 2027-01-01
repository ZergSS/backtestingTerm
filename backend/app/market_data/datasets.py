"""Frozen selections of daily archive versions. No provider or transient cache."""
import json
from datetime import UTC, date, datetime, time, timedelta
from hashlib import sha256

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert

from app.backtest.data import InstrumentKey
from app.market_data.archive import ArchiveIntegrityError, ArchiveNotFound, DayKey, blocks, metadata
from app.market_data.archive_jobs import DownloadRequest, JobConflict
from app.market_data.archive_quality import _latest, calendar_from, calendars
from app.models.market import Timeframe
from app.providers.base import ProviderError
from app.replay.aggregator import TimeframeAggregator

DAY = timedelta(days=1)
datasets = sa.Table(
    "market_archive_datasets", metadata,
    sa.Column("id", sa.String(64), primary_key=True),
    sa.Column("manifest", sa.JSON().with_variant(JSONB(), "postgresql"), nullable=False),
    sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
)
members = sa.Table(
    "market_archive_dataset_days", metadata,
    sa.Column("dataset_id", sa.String(64), sa.ForeignKey(datasets.c.id), primary_key=True),
    sa.Column("day", sa.Date, primary_key=True),
    sa.Column("block_id", sa.String(64), sa.ForeignKey(blocks.c.id), nullable=True),
    sa.Column("calendar_id", sa.String(64), sa.ForeignKey(calendars.c.id), nullable=True),
    sa.CheckConstraint("block_id IS NOT NULL OR calendar_id IS NOT NULL",
                       name="ck_dataset_day_evidence"),
)
sa.Index("ix_dataset_day_block", members.c.block_id)


def identity(manifest):
    return sha256(json.dumps(manifest, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def midnight(day):
    return datetime.combine(day, time.min, tzinfo=UTC)


async def latest_blocks(archive, instrument, start, end):
    latest = _latest(blocks, instrument, start, end)
    async with archive.catalog.engine.connect() as conn:
        return {r["day"]: r["id"] for r in (await conn.execute(
            sa.select(latest).where(latest.c.rank == 1))).mappings()}


class DatasetStore:
    def __init__(self, archive, downloads):
        self.archive = archive
        self.downloads = downloads
        self.engine = archive.catalog.engine

    async def create(self, request: DownloadRequest):
        ins = request.instrument
        start, end = request.start_day, request.end_day
        # Select immutable IDs, verify their bytes outside the queue lock,
        # then pin those exact IDs transactionally.
        async with self.engine.connect() as conn:
            block_query = _latest(blocks, ins, start, end)
            cal_query = _latest(calendars, ins, start, end)
            block_rows = {r["day"]: r for r in (await conn.execute(
                sa.select(block_query).where(block_query.c.rank == 1))).mappings()}
            cal_rows = {r["day"]: calendar_from(r) for r in (await conn.execute(
                sa.select(cal_query).where(cal_query.c.rank == 1))).mappings()}
        records, missing = [], []
        day = start
        while day < end:
            block = block_rows.get(day)
            calendar = cal_rows.get(day)
            if block is None and (calendar is None or calendar.sessions):
                missing.append(day.isoformat())
            else:
                records.append({"day": day.isoformat(),
                                "block_id": block["id"] if block else None,
                                "calendar_id": calendar.id if calendar else None,
                                "row_count": block["row_count"] if block else 0})
            day += DAY
        if missing:
            raise JobConflict(f"Missing archive days ({len(missing)}): {', '.join(missing[:8])}. "
                              "Download data or confirm a completely closed UTC day.")
        manifest = {"format_version": 1, "instrument": ins.model_dump(mode="json"),
                        "start_day": start.isoformat(), "end_day": end.isoformat(), "days": records}
        key = identity(manifest)
        # No network access, and no catalog mutation on corrupted input.
        reader = DatasetReader(self.archive, {"id": key, **manifest})
        async for _ in reader.pages(reader.start, reader.end):
            pass
        async with self.downloads.mutation() as conn:
            expected = {r["block_id"] for r in records if r["block_id"]}
            if expected:
                present = set((await conn.execute(sa.select(blocks.c.id).where(
                    blocks.c.id.in_(expected)))).scalars())
                if expected != present:
                    raise JobConflict("An archive block was removed during dataset creation; retry")
            insert = {"postgresql": pg_insert, "sqlite": sqlite_insert}[self.engine.dialect.name]
            result = await conn.execute(insert(datasets).values(
                id=key, manifest=manifest, created_at=datetime.now(UTC)
            ).on_conflict_do_nothing(index_elements=[datasets.c.id]).returning(datasets.c.id))
            if result.scalar_one_or_none() is not None:
                await conn.execute(members.insert(), [
                    {"dataset_id": key, "day": date.fromisoformat(r["day"]),
                     "block_id": r["block_id"], "calendar_id": r["calendar_id"]} for r in records])
        return await self.get(key)

    @staticmethod
    def _checked(row):
        manifest = row["manifest"]
        if identity(manifest) != row["id"]:
            raise ArchiveIntegrityError("Frozen dataset manifest checksum mismatch")
        return {"id": row["id"], "created_at": row["created_at"], **manifest}

    async def get(self, key):
        async with self.engine.connect() as conn:
            row = (await conn.execute(sa.select(datasets).where(datasets.c.id == key))).mappings().one_or_none()
        if row is None:
            raise ArchiveNotFound("Frozen dataset not found")
        return self._checked(row)

    async def list(self, limit=50, offset=0):
        async with self.engine.connect() as conn:
            rows = (await conn.execute(sa.select(datasets).order_by(
                datasets.c.created_at.desc(), datasets.c.id).limit(limit).offset(offset))).mappings()
            result = []
            for row in rows:
                item = self._checked(row)
                entries = item.pop("days")
                item["block_days"] = sum(bool(r["block_id"]) for r in entries)
                item["closed_days"] = sum(r["block_id"] is None for r in entries)
                item["partial_days"] = sum(0 < r["row_count"] < 1440 for r in entries)
                item["row_count"] = sum(r["row_count"] for r in entries)
                result.append(item)
            return result


class DatasetReader:
    def __init__(self, archive, manifest):
        self.archive = archive
        self.manifest = manifest
        self.instrument = InstrumentKey.model_validate(manifest["instrument"])
        self.start = midnight(date.fromisoformat(manifest["start_day"]))
        self.end = midnight(date.fromisoformat(manifest["end_day"]))
        self.entries = {date.fromisoformat(r["day"]): r for r in manifest["days"]}

    def validate(self, instrument, start, end):
        if instrument != self.instrument:
            raise ValueError("Instrument does not match frozen dataset")
        if start.utcoffset() is None or end.utcoffset() is None:
            raise ValueError("Expected timezone-aware dataset range")
        if not self.start <= start < end <= self.end:
            raise ValueError("Requested range (including warmup) is outside frozen dataset")

    async def pages(self, start, end):
        self.validate(self.instrument, start, end)
        day = start.astimezone(UTC).date()
        while midnight(day) < end:
            record = self.entries.get(day)
            if record is None:
                raise ProviderError(f"Frozen dataset has no entry for {day}")
            if record["block_id"]:
                try:
                    block = await self.archive.read(record["block_id"])
                except (ArchiveIntegrityError, ArchiveNotFound) as exc:
                    raise ProviderError(f"Frozen dataset archive error on {day}: {exc}") from exc
                if block.key != DayKey(instrument=self.instrument, day=day) or len(block.candles) != record["row_count"]:
                    raise ProviderError("Frozen dataset block does not match manifest")
                yield [row for row in block.candles if start <= row.open_time and row.close_time <= end]
            else:
                # The immutable confirmed-closed calendar is pinned by FK.
                yield []
            day += DAY

    async def load(self, provider, exchange, market, symbol, timeframe, start, end):
        instrument = InstrumentKey(exchange=exchange, market=market, symbol=symbol)
        self.validate(instrument, start, end)
        if timeframe != Timeframe.M1:
            raise ValueError("Frozen dataset contains 1m candles")
        result = []
        async for page in self.pages(start, end):
            result.extend(page)
        return result

    async def aggregate(self, start, end, timeframe, *, context=False, limit=None):
        self.validate(self.instrument, start, end)
        if timeframe == Timeframe.S30:
            raise ValueError("Frozen 1m dataset cannot provide 30s candles")
        agg = TimeframeAggregator(self.instrument.exchange, timeframe, 60, limit)
        async for page in self.pages(start, end):
            for row in page:
                agg.ingest(row, row.close_time)
        result = [b for b in agg.snapshot(end) if b.candle.open_time >= start or (context and not b.closed)]
        return tuple(result) if context else [b.candle for b in result if b.closed]
