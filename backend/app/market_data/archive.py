"""Immutable daily 1m OHLCV blocks; separate from the disposable HistoryLoader cache.

The database is the publication boundary. A completed file without a catalog
row is an orphan, never visible to readers. A catalog row without its exact
file is an integrity failure, never silently replaced from a provider.
"""
import asyncio
import json
import os
import re
from collections.abc import Iterable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from hashlib import sha256
from pathlib import Path
from uuid import uuid4

import polars as pl
import sqlalchemy as sa
from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert

from app.backtest.data import InstrumentKey
from app.models.market import Candle, Timeframe

SCHEMA_VERSION = 1
MINUTE = timedelta(minutes=1)
ROWS_PER_DAY = 1440
MAX_FILE_BYTES = 16 * 1024**2
HEX_ID = re.compile(r"[0-9a-f]{64}")
PARQUET_SCHEMA = {
    "open_time": pl.Datetime("us", "UTC"),
    "close_time": pl.Datetime("us", "UTC"),
    **{field: pl.Float64 for field in ("open", "high", "low", "close", "volume")},
}
metadata = sa.MetaData()
blocks = sa.Table(
    "market_archive_blocks", metadata,
    sa.Column("id", sa.String(64), primary_key=True),
    sa.Column("schema_version", sa.Integer, nullable=False),
    sa.Column("exchange", sa.String(10), nullable=False),
    sa.Column("market", sa.String(10), nullable=False),
    sa.Column("symbol", sa.String(128), nullable=False),
    sa.Column("timeframe", sa.String(4), nullable=False),
    sa.Column("day", sa.Date, nullable=False),
    sa.Column("row_count", sa.Integer, nullable=False),
    sa.Column("file_bytes", sa.BigInteger, nullable=False),
    sa.Column("file_sha256", sa.String(64), nullable=False),
    sa.Column("source", sa.String(128), nullable=False),
    sa.Column("published_at", sa.DateTime(timezone=True), nullable=False),
    sa.CheckConstraint("schema_version = 1", name="ck_archive_schema"),
    sa.CheckConstraint("timeframe = '1m'", name="ck_archive_timeframe"),
    sa.CheckConstraint("row_count BETWEEN 1 AND 1440", name="ck_archive_rows"),
    sa.CheckConstraint("file_bytes > 0", name="ck_archive_size"),
)
sa.Index("ix_archive_instrument_day", blocks.c.exchange, blocks.c.market,
         blocks.c.symbol, blocks.c.timeframe, blocks.c.day, blocks.c.published_at)


class ArchiveIntegrityError(RuntimeError):
    """Missing, unreadable or inconsistent published archive data."""


class ArchiveNotFound(LookupError):
    pass


class DayKey(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    instrument: InstrumentKey
    day: date

    @model_validator(mode="after")
    def validate_key(self):
        if self.instrument.base_timeframe != Timeframe.M1:
            raise ValueError("Archive v1 supports 1m only")
        if len(self.instrument.symbol) > 128:
            raise ValueError("Archive symbol too long")
        return self

    @property
    def start(self):
        return datetime.combine(self.day, time.min, tzinfo=UTC)

    @property
    def end(self):
        return self.start + timedelta(days=1)


@dataclass(frozen=True, slots=True)
class DayBlock:
    key: DayKey
    id: str
    candles: tuple[Candle, ...]
    # Observed absent grid intervals. NOT a statement about exchange sessions,
    # network availability or whether trading should have occurred.
    missing: tuple[tuple[datetime, datetime], ...]

    @property
    def coverage(self):
        return "full_grid" if not self.missing else "partial_grid"


def validate_day(key: DayKey, rows: Iterable[Candle], *, now: datetime | None = None) -> DayBlock:
    now = datetime.now(UTC) if now is None else now
    if now.utcoffset() is None or key.end > now:
        raise ValueError("Only completed UTC archive days are supported")
    clean = []
    missing = []
    previous = key.start
    for candle in rows:
        if candle.open_time.utcoffset() is None or candle.close_time.utcoffset() is None:
            raise ValueError("Expected timezone-aware candle")
        row = Candle.model_validate({
            **candle.model_dump(),
            "open_time": candle.open_time.astimezone(UTC),
            "close_time": candle.close_time.astimezone(UTC),
        })
        if (row.open_time < previous or row.close_time > key.end
                or row.open_time.second or row.open_time.microsecond
                or row.close_time - row.open_time != MINUTE):
            raise ValueError("Duplicate, unordered, overlapping or out-of-range 1m candle")
        if min(row.open, row.high, row.low, row.close) <= 0:
            raise ValueError("Nonpositive trading price")
        if row.open_time > previous:
            missing.append((previous, row.open_time))
        clean.append(row)
        previous = row.close_time
    # An empty response cannot establish anything about historical availability.
    # No empty block is published until a coverage/calendar model exists.
    if not clean:
        raise ValueError("Empty history cannot be published")
    if previous < key.end:
        missing.append((previous, key.end))
    # Stable logical identity, independent of Parquet encoding, source,
    # retrieval time or timezone spelling. Physical checksum is separate.
    digest = sha256()
    digest.update(json.dumps({"schema": SCHEMA_VERSION, "key": key.model_dump(mode="json")},
                             sort_keys=True, separators=(",", ":")).encode())
    for row in clean:
        payload = row.model_dump(mode="json")
        for field in ("open", "high", "low", "close", "volume"):
            if payload[field] == 0:
                payload[field] = 0.0
        digest.update(b"\n")
        digest.update(json.dumps(payload, sort_keys=True, separators=(",", ":"),
                                 allow_nan=False).encode())
    return DayBlock(key, digest.hexdigest(), tuple(clean), tuple(missing))


class ArchiveEntry(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    id: str = Field(pattern=r"^[a-f0-9]{64}$")
    schema_version: int
    key: DayKey
    row_count: int = Field(ge=1, le=ROWS_PER_DAY)
    file_bytes: int = Field(gt=0)
    file_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    source: str = Field(min_length=1, max_length=128)
    published_at: datetime

    @property
    def coverage(self):
        return "full_grid" if self.row_count == ROWS_PER_DAY else "partial_grid"


def _key_columns(key):
    instrument = key.instrument
    return {"exchange": instrument.exchange.value, "market": instrument.market,
                "symbol": instrument.symbol, "timeframe": instrument.base_timeframe.value,
                "day": key.day}


def _entry(row):
    row = dict(row)
    day = row.pop("day")
    instrument = InstrumentKey(exchange=row.pop("exchange"), market=row.pop("market"),
                               symbol=row.pop("symbol"), base_timeframe=row.pop("timeframe"))
    stamp = row["published_at"]
    # SQLite's test dialect lacks native timestamptz; timestamps inserted here
    # are UTC. PostgreSQL returns aware timestamps.
    row["published_at"] = stamp.replace(tzinfo=UTC) if stamp.tzinfo is None else stamp.astimezone(UTC)
    return ArchiveEntry(key=DayKey(day=day, instrument=instrument), **row)


class ArchiveCatalog:
    def __init__(self, engine):
        self.engine = engine

    async def publish(self, entry):
        values = {**entry.model_dump(exclude={"key"}), **_key_columns(entry.key)}
        # PostgreSQL and the disposable SQLite test dialect both support a
        # conflict-safe immutable insert. Concurrent identical publications
        # return the first committed provenance; revised prices create new IDs.
        insert = {"postgresql": pg_insert, "sqlite": sqlite_insert}[self.engine.dialect.name]
        async with self.engine.begin() as conn:
            await conn.execute(insert(blocks).values(**values).on_conflict_do_nothing(
                index_elements=[blocks.c.id]))
            row = (await conn.execute(sa.select(blocks).where(
                blocks.c.id == entry.id))).mappings().one()
            return _entry(row)

    async def get(self, block_id):
        async with self.engine.connect() as conn:
            row = (await conn.execute(sa.select(blocks).where(
                blocks.c.id == block_id))).mappings().one_or_none()
        if row is None:
            raise ArchiveNotFound("Archive block not published")
        return _entry(row)

    async def versions(self, key: DayKey, *, limit=100):
        if not 1 <= limit <= 1000:
            raise ValueError("Invalid archive page size")
        query = sa.select(blocks).filter_by(**_key_columns(key)).order_by(
            blocks.c.published_at.desc(), blocks.c.id).limit(limit)
        async with self.engine.connect() as conn:
            return tuple(_entry(row) for row in (await conn.execute(query)).mappings())


class ArchiveStore:
    """File operations off the async loop, catalog transactions are short."""
    def __init__(self, engine, directory):
        self.catalog = ArchiveCatalog(engine)
        self.directory = Path(directory) / "blocks-v1"
        self.directory.mkdir(parents=True, exist_ok=True)

    def path(self, block_id):
        if not HEX_ID.fullmatch(block_id):
            raise ValueError("Invalid archive ID")
        return self.directory / (block_id + ".parquet")

    @asynccontextmanager
    async def guard(self, block_id):
        """Serialize file publication, verification and explicit removal across workers."""
        self.path(block_id)
        import fcntl  # Linux Docker volume, including Docker Desktop
        locks = self.directory / ".locks"
        locks.mkdir(exist_ok=True)
        with (locks / block_id[:2]).open("a+b") as lock:
            while True:
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    await asyncio.sleep(.025)
            yield

    @staticmethod
    def _physical(path):
        # Each daily block is small; hash the actual file, not just its name.
        with path.open("rb") as stream:
            raw = stream.read(MAX_FILE_BYTES + 1)
        if not raw or len(raw) > MAX_FILE_BYTES:
            raise ArchiveIntegrityError("Archive file size outside limits")
        return len(raw), sha256(raw).hexdigest()

    def _read_file(self, key, block_id, *, path=None):
        path = self.path(block_id) if path is None else path
        try:
            if pl.read_parquet_schema(path) != PARQUET_SCHEMA:
                raise ValueError("Unexpected archive schema")
            frame = pl.read_parquet(path, n_rows=ROWS_PER_DAY+1)
            if frame.schema != PARQUET_SCHEMA or not 1 <= frame.height <= ROWS_PER_DAY:
                raise ValueError("Unexpected archive schema or row count")
            block = validate_day(key, (Candle.model_validate(row) for row in frame.to_dicts()))
            if block.id != block_id:
                raise ValueError("Logical archive checksum mismatch")
            return block
        except Exception as exc:
            raise ArchiveIntegrityError(f"Invalid archive block {block_id}: {exc}") from exc

    def _write(self, block):
        path = self.path(block.id)
        temp = self.directory / (uuid4().hex + ".tmp")
        try:
            if not path.exists():
                frame = pl.DataFrame([row.model_dump() for row in block.candles],
                                     schema=PARQUET_SCHEMA)
                frame.write_parquet(temp, compression="zstd")
                with temp.open("rb") as stream:
                    os.fsync(stream.fileno())
                # Atomic no-overwrite publication within the same filesystem.
                # Concurrent writers cannot replace an already published file.
                try:
                    os.link(temp, path)
                except FileExistsError:
                    pass
            # Reuse a pristine orphan after a failed DB transaction, but
            # never conceal corruption by overwriting an existing file.
            size, checksum = self._physical(path)
            self._read_file(block.key, block.id)
            # Archive lives in a Linux Docker volume (also on Windows).
            fd = os.open(self.directory, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
            return size, checksum
        finally:
            temp.unlink(missing_ok=True)

    async def publish(self, key: DayKey, rows: Iterable[Candle], *, source: str):
        if not isinstance(source, str) or not source.strip() or len(source) > 128:
            raise ValueError("Invalid archive source label")
        block = await asyncio.to_thread(validate_day, key, rows)
        async with self.guard(block.id):
            return await self._publish_block(key, block, source)

    async def _publish_block(self, key, block, source):
        # An existing catalog row must always match the original bytes. Do
        # not re-create a missing file even if supplied the same candle data.
        try:
            existing = await self.catalog.get(block.id)
        except ArchiveNotFound:
            pass
        else:
            await asyncio.to_thread(self._verified, existing)
            return existing
        size, checksum = await asyncio.to_thread(self._write, block)
        entry = ArchiveEntry(id=block.id, key=key, schema_version=SCHEMA_VERSION,
                             row_count=len(block.candles), file_bytes=size, file_sha256=checksum,
                             source=source.strip(), published_at=datetime.now(UTC))
        stored = await self.catalog.publish(entry)
        if (stored.key != entry.key or stored.schema_version != entry.schema_version
                or stored.row_count != entry.row_count or stored.file_bytes != size
                or stored.file_sha256 != checksum):
            raise ArchiveIntegrityError("Catalog conflicts with immutable archive file")
        return stored

    def _verified(self, entry):
        if entry.schema_version != SCHEMA_VERSION:
            raise ArchiveIntegrityError("Unsupported archive schema version")
        try:
            size, checksum = self._physical(self.path(entry.id))
        except OSError as exc:
            raise ArchiveIntegrityError("Published archive file missing or unreadable") from exc
        if size != entry.file_bytes or checksum != entry.file_sha256:
            raise ArchiveIntegrityError("Physical archive checksum mismatch")
        block = self._read_file(entry.key, entry.id)
        if len(block.candles) != entry.row_count:
            raise ArchiveIntegrityError("Catalog row count mismatch")
        return block

    async def read(self, block_id):
        async with self.guard(block_id):
            entry = await self.catalog.get(block_id)
            return await asyncio.to_thread(self._verified, entry)
