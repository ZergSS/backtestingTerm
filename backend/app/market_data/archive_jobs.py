"""Durable daily download queue for the persistent market archive."""
import asyncio
import logging
from contextlib import asynccontextmanager
from datetime import UTC, date, datetime, timedelta
from typing import Literal
from uuid import uuid4

import sqlalchemy as sa
from pydantic import BaseModel, ConfigDict, model_validator
from sqlalchemy.exc import SQLAlchemyError

from app.backtest.data import InstrumentKey
from app.history_period import history_deadline
from app.market_data.archive import ArchiveStore, DayKey, metadata
from app.providers.base import ProviderError
from app.providers.network import permanent_download_failure

log = logging.getLogger(__name__)
MAX_ACTIVE = 4
ACTIVE = ("queued", "running")
TERMINAL = ("completed", "cancelled", "failed")
DAY = timedelta(days=1)
QUEUE_LOCK = 68130273
WORKER_LOCK = 68130274

jobs = sa.Table(
    "market_archive_jobs", metadata,
    sa.Column("id", sa.String(32), primary_key=True),
    sa.Column("exchange", sa.String(10), nullable=False),
    sa.Column("market", sa.String(10), nullable=False),
    sa.Column("symbol", sa.String(128), nullable=False),
    sa.Column("timeframe", sa.String(4), nullable=False),
    sa.Column("start_day", sa.Date, nullable=False),
    sa.Column("end_day", sa.Date, nullable=False),
    sa.Column("next_day", sa.Date, nullable=False),
    sa.Column("mode", sa.String(10), nullable=False),
    sa.Column("status", sa.String(12), nullable=False),
    sa.Column("cancel_requested", sa.Boolean, nullable=False),
    sa.Column("owner", sa.String(32), nullable=True),
    sa.Column("error", sa.String(500), nullable=True),
    sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
    sa.CheckConstraint("start_day < end_day AND next_day >= start_day AND next_day <= end_day",
                       name="ck_archive_job_period"),
    sa.CheckConstraint("timeframe = '1m'", name="ck_archive_job_tf"),
    sa.CheckConstraint("mode IN ('missing','refresh')", name="ck_archive_job_mode"),
    sa.CheckConstraint("status IN ('queued','running','completed','cancelled','failed')",
                       name="ck_archive_job_status"),
)
sa.Index("ix_archive_jobs_status_created", jobs.c.status, jobs.c.created_at)
days = sa.Table(
    "market_archive_job_days", metadata,
    sa.Column("job_id", sa.String(32), sa.ForeignKey(jobs.c.id), primary_key=True),
    sa.Column("day", sa.Date, primary_key=True),
    sa.Column("outcome", sa.String(10), nullable=False),
    sa.Column("block_id", sa.String(64), sa.ForeignKey("market_archive_blocks.id"), nullable=True),
    sa.Column("row_count", sa.Integer, nullable=False),
    sa.Column("duplicate_count", sa.Integer, nullable=True),
    sa.Column("observed_at", sa.DateTime(timezone=True), nullable=True),
    sa.CheckConstraint("duplicate_count IS NULL OR duplicate_count >= 0", name="ck_archive_day_duplicates"),
    sa.CheckConstraint(
        "(outcome = 'empty' AND block_id IS NULL AND row_count = 0) OR "
        "(outcome IN ('fetched','reused') AND block_id IS NOT NULL AND row_count BETWEEN 1 AND 1440)",
        name="ck_archive_job_day_outcome"),
)


class JobNotFound(LookupError):
    pass


class JobConflict(RuntimeError):
    pass


class LostClaim(RuntimeError):
    pass


class JobCancelled(Exception):
    pass


class DownloadRequest(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    instrument: InstrumentKey
    start_day: date
    end_day: date
    mode: Literal["missing", "refresh"] = "missing"

    @model_validator(mode="after")
    def check_period(self):
        begin = DayKey(instrument=self.instrument, day=self.start_day)
        if not self.start_day < self.end_day <= datetime.now(UTC).date():
            raise ValueError("Expected historical UTC start_day < exclusive end_day")
        end = datetime.combine(self.end_day, datetime.min.time(), tzinfo=UTC)
        if end > history_deadline(begin.start):
            raise ValueError("Download interval must not exceed 24 calendar months")
        return self


def utcnow():
    return datetime.now(UTC)


def key_for(row):
    return DayKey(day=row["next_day"], instrument=InstrumentKey(
        exchange=row["exchange"], market=row["market"], symbol=row["symbol"],
        base_timeframe=row["timeframe"]))


class DownloadStore:
    def __init__(self, engine):
        self.engine = engine
        # The SQLite path is a disposable single-process test dialect.
        self.local_lock = asyncio.Lock()

    @asynccontextmanager
    async def mutation(self):
        async with self.local_lock, self.engine.begin() as conn:
            if self.engine.dialect.name == "postgresql":
                await conn.execute(sa.text("SELECT pg_advisory_xact_lock(:key)"), {"key": QUEUE_LOCK})
            yield conn

    @asynccontextmanager
    async def worker_lock(self):
        """One scheduler across backend processes; connection owns PG lock."""
        async def local_check():
            return None
        if self.engine.dialect.name != "postgresql":
            yield local_check
            return
        async with self.engine.connect() as conn:
            acquired = False
            try:
                acquired = await conn.scalar(sa.text("SELECT pg_try_advisory_lock(:key)"),
                                             {"key": WORKER_LOCK})
                await conn.commit()

                async def check():
                    # A lost connection loses its session lock. Do not recover
                    # or claim work on a replacement connection implicitly.
                    if conn.invalidated:
                        raise ConnectionError("Archive scheduler lock connection lost")
                    await conn.execute(sa.text("SELECT 1"))
                    await conn.commit()

                yield check if acquired else None
            except BaseException:
                # The acquire response could be lost after the server took
                # the lock. Closing the physical session releases it.
                await conn.invalidate()
                acquired = False
                raise
            finally:
                if acquired:
                    try:
                        await conn.execute(sa.text("SELECT pg_advisory_unlock(:key)"), {"key": WORKER_LOCK})
                        await conn.commit()
                    except BaseException:
                        await conn.invalidate()
                        raise

    async def _capacity(self, conn):
        count = await conn.scalar(sa.select(sa.func.count()).select_from(jobs)
                                  .where(jobs.c.status.in_(ACTIVE)))
        if count >= MAX_ACTIVE:
            raise JobConflict("Archive download queue is full")

    async def create(self, request: DownloadRequest):
        ins = request.instrument
        row = {"id": uuid4().hex, "exchange": ins.exchange.value, "market": ins.market,
                   "symbol": ins.symbol, "timeframe": ins.base_timeframe.value,
                   "start_day": request.start_day, "end_day": request.end_day, "next_day": request.start_day,
                   "mode": request.mode, "status": "queued", "cancel_requested": False, "owner": None, "error": None,
                   "created_at": utcnow(), "updated_at": utcnow()}
        async with self.mutation() as conn:
            await self._capacity(conn)
            await conn.execute(jobs.insert().values(**row))
        return await self.get(row["id"])

    async def _row(self, conn, job_id, *, locked=False):
        query = sa.select(jobs).where(jobs.c.id == job_id)
        if locked:
            query = query.with_for_update()
        row = (await conn.execute(query)).mappings().one_or_none()
        if row is None:
            raise JobNotFound("Archive download job not found")
        return dict(row)

    @staticmethod
    def _projection():
        # One statement: day outcomes and cursor are from the same DB snapshot.
        counts = [
            sa.select(sa.func.count()).select_from(days).where(
                days.c.job_id == jobs.c.id, days.c.outcome == outcome
            ).scalar_subquery().label(outcome + "_days")
            for outcome in ("fetched", "reused", "empty")
        ]
        observed = sa.select(sa.func.coalesce(sa.func.sum(days.c.row_count), 0)).where(
            days.c.job_id == jobs.c.id).scalar_subquery().label("observed_candles")
        partial = sa.select(sa.func.count()).select_from(days).where(
            days.c.job_id == jobs.c.id, days.c.row_count.between(1, 1439)
        ).scalar_subquery().label("partial_grid_days")
        return sa.select(jobs, *counts, observed, partial)

    async def get(self, job_id):
        async with self.engine.connect() as conn:
            row = (await conn.execute(self._projection().where(jobs.c.id == job_id))
                   ).mappings().one_or_none()
        if row is None:
            raise JobNotFound("Archive download job not found")
        return self._summary(row)

    @staticmethod
    def _summary(row):
        row = dict(row)
        row.pop("owner", None)
        row["total_days"] = (row["end_day"] - row["start_day"]).days
        row["processed_days"] = (row["next_day"] - row["start_day"]).days
        return row

    async def list(self, limit=50, offset=0):
        async with self.engine.connect() as conn:
            rows = (await conn.execute(self._projection().order_by(
                jobs.c.created_at.desc(), jobs.c.id).limit(limit).offset(offset))).mappings()
            return [self._summary(row) for row in rows]

    async def results(self, job_id, limit=100, offset=0):
        async with self.engine.connect() as conn:
            await self._row(conn, job_id)
            return [dict(row) for row in (await conn.execute(sa.select(days)
                    .where(days.c.job_id == job_id).order_by(days.c.day)
                    .limit(limit).offset(offset))).mappings()]

    async def delete_history(self, job_id):
        async with self.mutation() as conn:
            row = await self._row(conn, job_id, locked=True)
            if row["status"] not in TERMINAL:
                raise JobConflict("Stop the active job before deleting its history")
            await conn.execute(days.delete().where(days.c.job_id == job_id))
            await conn.execute(jobs.delete().where(jobs.c.id == job_id))

    async def cancel(self, job_id):
        async with self.mutation() as conn:
            row = await self._row(conn, job_id, locked=True)
            if row["status"] in ACTIVE:
                values = {"cancel_requested": True, "updated_at": utcnow()}
                if row["status"] == "queued":
                    values.update(status="cancelled", owner=None)
                await conn.execute(jobs.update().where(jobs.c.id == job_id).values(**values))
        return await self.get(job_id)

    async def resume(self, job_id):
        async with self.mutation() as conn:
            row = await self._row(conn, job_id, locked=True)
            if row["status"] not in ("failed", "cancelled"):
                raise JobConflict("Only failed or cancelled jobs can be resumed")
            await self._capacity(conn)
            await conn.execute(jobs.update().where(jobs.c.id == job_id).values(
                status="queued", owner=None, cancel_requested=False, error=None, updated_at=utcnow()))
        return await self.get(job_id)

    async def recover(self):
        """Called only by the scheduler holding the exclusive worker lock."""
        async with self.mutation() as conn:
            await conn.execute(jobs.update().where(jobs.c.status == "running").values(
                status=sa.case((jobs.c.cancel_requested, "cancelled"), else_="queued"),
                owner=None, updated_at=utcnow()))

    async def claim(self):
        async with self.mutation() as conn:
            row = (await conn.execute(sa.select(jobs).where(jobs.c.status == "queued")
                    .order_by(jobs.c.created_at, jobs.c.id).limit(1).with_for_update()
                    )).mappings().one_or_none()
            if row is None:
                return None
            values = {"status": "running", "owner": uuid4().hex, "updated_at": utcnow()}
            await conn.execute(jobs.update().where(jobs.c.id == row["id"]).values(**values))
            return {**row, **values}

    async def current(self, job_id, owner):
        async with self.engine.connect() as conn:
            row = await self._row(conn, job_id)
        if row["status"] != "running" or row["owner"] != owner:
            raise LostClaim("Archive job claim lost")
        return row

    async def checkpoint(self, job_id, owner, day, outcome, block_id, row_count, duplicate_count=None):
        # The day result and cursor commit together; a crash before this point
        # may leave a valid archive block, but cannot skip an unrecorded day.
        async with self.mutation() as conn:
            row = await self._row(conn, job_id, locked=True)
            if row["status"] != "running" or row["owner"] != owner or row["next_day"] != day:
                raise LostClaim("Archive checkpoint claim lost")
            next_day = day + DAY
            status = ("completed" if next_day == row["end_day"] else
                      "cancelled" if row["cancel_requested"] else "running")
            await conn.execute(days.insert().values(job_id=job_id, day=day,
                               outcome=outcome, block_id=block_id, row_count=row_count, duplicate_count=duplicate_count,
                               observed_at=utcnow()))
            await conn.execute(jobs.update().where(jobs.c.id == job_id).values(
                next_day=next_day, status=status, owner=owner if status == "running" else None,
                updated_at=utcnow()))
            return status

    async def finish(self, job_id, owner, status, error=None):
        async with self.mutation() as conn:
            row = await self._row(conn, job_id, locked=True)
            if row["status"] != "running" or row["owner"] != owner:
                raise LostClaim("Archive job claim lost")
            if row["cancel_requested"]:
                status, error = "cancelled", None
            await conn.execute(jobs.update().where(jobs.c.id == job_id).values(
                status=status, error=error, owner=None, updated_at=utcnow()))


class DownloadService:
    def __init__(self, store: DownloadStore, archive: ArchiveStore, fetch, *,
                 day_timeout=180, poll=.25, retry_delay=2, day_attempts=3):
        self.store, self.archive, self.fetch = store, archive, fetch
        self.day_timeout, self.poll, self.retry_delay = day_timeout, poll, retry_delay
        if not 1<=day_attempts<=5: raise ValueError("Invalid archive retry count")
        self.day_attempts=day_attempts
        self.wake = asyncio.Event()
        self.worker = None

    def start(self):
        if self.worker is None:
            self.worker = asyncio.create_task(self._loop())

    def notify(self):
        self.wake.set()

    async def stop(self):
        if self.worker is not None:
            self.worker.cancel()
            try:
                await self.worker
            except asyncio.CancelledError:
                pass
            finally:
                self.worker = None

    async def _wait(self, seconds=1):
        try:
            await asyncio.wait_for(self.wake.wait(), timeout=seconds)
        except TimeoutError:
            pass
        self.wake.clear()

    async def _loop(self):
        while True:
            try:
                async with self.store.worker_lock() as guard:
                    if guard is not None:
                        await guard()
                        await self.store.recover()
                        while True:
                            await guard()
                            row = await self.store.claim()
                            if row is None:
                                await self._wait()
                            else:
                                await self.execute(row, guard=guard)
            except (SQLAlchemyError, OSError, LostClaim):
                log.warning("Archive scheduler database/storage unavailable")
            await self._wait(3)

    async def _check(self, row):
        current = await self.store.current(row["id"], row["owner"])
        if current["cancel_requested"]:
            raise JobCancelled()
        return current

    async def _cancellable(self, row, operation):
        task = asyncio.create_task(operation)
        deadline = asyncio.get_running_loop().time() + self.day_timeout
        try:
            while not task.done():
                await self._check(row)
                remaining = deadline - asyncio.get_running_loop().time()
                if remaining <= 0:
                    raise TimeoutError("Archive day download timed out")
                await asyncio.wait({task}, timeout=min(remaining, self.poll))
            return task.result()
        finally:
            if not task.done():
                task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def _download(self, row, key):
        # Provider transports already pace requests and retry transient HTTP
        # failures. Bounded additional attempts cover entire-day failures.
        for attempt in range(self.day_attempts):
            try:
                return await self._cancellable(row, self.fetch(key))
            except (ProviderError, TimeoutError) as exc:
                if attempt+1==self.day_attempts or permanent_download_failure(exc):
                    raise
                await self._cancellable(row, asyncio.sleep(min(60,self.retry_delay*2**attempt)))

    async def execute(self, row, *, guard=None):
        job_id, owner = row["id"], row["owner"]
        try:
            while True:
                if guard is not None:
                    await guard()
                row = await self._check(row)
                key = key_for(row)
                duplicate_count = None
                versions = (await self.archive.catalog.versions(key, limit=1)
                            if row["mode"] == "missing" else ())
                if versions:
                    entry = versions[0]
                    await self.archive.read(entry.id)
                    outcome, block_id, count = "reused", entry.id, entry.row_count
                else:
                    rows = await self._download(row, key)
                    duplicate_count = getattr(rows, "duplicate_count", None)
                    await self._check(row)
                    if rows:
                        entry = await self.archive.publish(key, rows, source=f"{key.instrument.exchange.value}:rest")
                        outcome, block_id, count = "fetched", entry.id, entry.row_count
                    else:
                        # An empty successful response is an observation, not
                        # proof of a no-trade day or an archive published block.
                        outcome, block_id, count = "empty", None, 0
                if guard is not None:
                    await guard()
                status = await self.store.checkpoint(job_id, owner, key.day, outcome, block_id, count, duplicate_count)
                if status != "running":
                    return
        except JobCancelled:
            await self.store.finish(job_id, owner, "cancelled")
        except LostClaim:
            return
        except (SQLAlchemyError, ConnectionError):
            raise  # recover the interrupted cursor once the DB is available
        except (ProviderError, TimeoutError, ValueError, OSError, RuntimeError) as exc:
            # No URLs/credentials/SQL details. Provider errors already describe
            # their safe exchange context; unexpected storage failures are generic.
            error = (str(exc)[:500] if isinstance(exc, (ProviderError, ValueError, TimeoutError))
                     else f"Archive storage/execution failure ({type(exc).__name__})")
            await self.store.finish(job_id, owner, "failed", error)
        except Exception as exc:
            log.exception("Unexpected archive job failure")
            await self.store.finish(job_id, owner, "failed", type(exc).__name__)
