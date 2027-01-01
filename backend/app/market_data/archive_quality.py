"""Conservative archive quality reports; no fabricated candles or trading calendars."""
import json
from datetime import UTC, date, datetime, timedelta
from hashlib import sha256
from typing import Literal

import sqlalchemy as sa
from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert

from app.backtest.data import InstrumentKey
from app.history_period import history_deadline
from app.market_data.archive import (
    ArchiveIntegrityError,
    ArchiveNotFound,
    DayBlock,
    DayKey,
    blocks,
    metadata,
)
from app.market_data.archive_jobs import days, jobs
from app.models.market import Exchange

GRID = 1440
DAY = timedelta(days=1)
calendars = sa.Table(
    "market_archive_calendars", metadata,
    sa.Column("id", sa.String(64), primary_key=True),
    sa.Column("exchange", sa.String(10), nullable=False),
    sa.Column("market", sa.String(10), nullable=False),
    sa.Column("symbol", sa.String(128), nullable=False),
    sa.Column("timeframe", sa.String(4), nullable=False),
    sa.Column("day", sa.Date, nullable=False),
    sa.Column("schedule", sa.JSON().with_variant(JSONB(), "postgresql"), nullable=False),
    sa.Column("source", sa.String(500), nullable=False),
    sa.Column("label", sa.String(100), nullable=False),
    sa.Column("published_at", sa.DateTime(timezone=True), nullable=False),
    sa.CheckConstraint("timeframe = '1m'", name="ck_archive_calendar_tf"),
)
sa.Index("ix_archive_calendar_key", calendars.c.exchange, calendars.c.market,
         calendars.c.symbol, calendars.c.timeframe, calendars.c.day, calendars.c.published_at)


class MinuteRange(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    start: int = Field(ge=0, lt=GRID, strict=True)
    end: int = Field(gt=0, le=GRID, strict=True)

    @model_validator(mode="after")
    def check_range(self):
        if self.start >= self.end:
            raise ValueError("Invalid minute range")
        return self


class CalendarDay(BaseModel):
    """Complete UTC-day schedule, supplied by a trusted local operator.

    Empty sessions explicitly declare a closed day. Partial or unknown
    schedules must not be submitted as complete.
    """
    model_config = ConfigDict(frozen=True, extra="forbid", str_strip_whitespace=True)
    key: DayKey
    sessions: tuple[MinuteRange, ...] = Field(max_length=1440)
    source: str = Field(min_length=1, max_length=500)
    label: str = Field(default="", max_length=100)
    confirmed: Literal[True]

    @model_validator(mode="after")
    def validate_sessions(self):
        if self.key.end > datetime.now(UTC):
            raise ValueError("Only completed UTC calendar days are accepted")
        previous = 0
        for session in self.sessions:
            if session.start < previous:
                raise ValueError("Overlapping or unordered trading sessions")
            previous = session.end
        return self

    @property
    def id(self):
        payload = {"schema": 1, **self.model_dump(mode="json")}
        return sha256(json.dumps(payload, sort_keys=True, separators=(",", ":"),
                                 ensure_ascii=False).encode()).hexdigest()


class CalendarBatch(BaseModel):
    model_config = ConfigDict(extra="forbid")
    entries: tuple[CalendarDay, ...] = Field(min_length=1, max_length=100)

    @model_validator(mode="after")
    def distinct_days(self):
        keys = [entry.key.model_dump_json() for entry in self.entries]
        if len(set(keys)) != len(keys):
            raise ValueError("Duplicate calendar day in batch")
        return self


class QualityRequest(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    instrument: InstrumentKey
    start_day: date
    end_day: date
    offset: int = Field(default=0, ge=0, le=731)
    limit: int = Field(default=31, ge=1, le=31)
    include_intervals: bool = False

    @model_validator(mode="after")
    def check_period(self):
        key = DayKey(instrument=self.instrument, day=self.start_day)
        if not self.start_day < self.end_day <= datetime.now(UTC).date():
            raise ValueError("Expected historical start_day < exclusive end_day")
        if datetime.combine(self.end_day, datetime.min.time(), tzinfo=UTC) > history_deadline(key.start):
            raise ValueError("Quality interval must not exceed 24 calendar months")
        return self


def instrument_columns(ins):
    return {"exchange": ins.exchange.value, "market": ins.market, "symbol": ins.symbol,
            "timeframe": ins.base_timeframe.value}


def instrument_filter(table, ins):
    return [getattr(table.c, k) == v for k, v in instrument_columns(ins).items()]


def key_from(row):
    return DayKey(day=row["day"], instrument=InstrumentKey(
        exchange=row["exchange"], market=row["market"], symbol=row["symbol"],
        base_timeframe=row["timeframe"]))


def calendar_from(row):
    result = CalendarDay(key=key_from(row), sessions=row["schedule"],
                         source=row["source"], label=row["label"], confirmed=True)
    if result.id != row["id"]:
        raise ArchiveIntegrityError("Calendar identity mismatch")
    return result


class CalendarStore:
    def __init__(self, engine):
        self.engine = engine

    async def publish(self, batch: CalendarBatch):
        insert = {"postgresql": pg_insert, "sqlite": sqlite_insert}[self.engine.dialect.name]
        ids = []
        async with self.engine.begin() as conn:
            for entry in batch.entries:
                values = {"id": entry.id, **instrument_columns(entry.key.instrument),
                          "day": entry.key.day, "schedule": [s.model_dump() for s in entry.sessions],
                          "source": entry.source, "label": entry.label,
                          "published_at": datetime.now(UTC)}
                await conn.execute(insert(calendars).values(**values).on_conflict_do_nothing(
                    index_elements=[calendars.c.id]))
                ids.append(entry.id)
        return ids

    async def get(self, calendar_id):
        async with self.engine.connect() as conn:
            row = (await conn.execute(sa.select(calendars).where(calendars.c.id == calendar_id))
                   ).mappings().one_or_none()
        if row is None:
            raise ArchiveNotFound("Archive calendar revision not found")
        return calendar_from(row)


def _runs(labels, key):
    """Compact intervals; endpoints are UTC minutes from midnight."""
    output = []
    start = 0
    while start < GRID:
        label = labels[start]
        end = start+1
        while end < GRID and labels[end] == label:
            end += 1
        if label != "observed":
            output.append({"start": start, "end": end, "kind": label,
                           "start_utc": key.start+timedelta(minutes=start),
                           "end_utc": key.start+timedelta(minutes=end)})
        start = end
    return output


def assess(key: DayKey, block: DayBlock | None, calendar: CalendarDay | None = None,
           *, integrity_error=False, include_intervals=False, block_id=None):
    if (block is not None and block.key != key) or (calendar is not None and calendar.key != key):
        raise ValueError("Quality input belongs to a different instrument/day")
    # A nominal round-the-clock market is not a verified historical schedule.
    # MOEX weekends, holidays, evening sessions and halts are never inferred.
    basis = ("operator_confirmed" if calendar else
             "nominal_continuous" if key.instrument.exchange == Exchange.BYBIT else "unknown")
    scheduled = None
    if calendar is not None:
        scheduled = set()
        for interval in calendar.sessions:
            scheduled.update(range(interval.start, interval.end))
    elif basis == "nominal_continuous":
        scheduled = set(range(GRID))
    observed = ({int((row.open_time-key.start).total_seconds()//60) for row in block.candles}
                if block is not None else set())
    labels = []
    for minute in range(GRID):
        if integrity_error:
            status = "unknown"
        elif minute in observed:
            status = "outside_schedule" if scheduled is not None and minute not in scheduled else "observed"
        elif scheduled is None:
            status = "unknown"
        elif minute in scheduled:
            status = "expected_missing"
        else:
            status = "scheduled_closed"
        labels.append(status)
    missing = labels.count("expected_missing")
    outside = labels.count("outside_schedule")
    status = "corrupt" if integrity_error else "verified" if block is not None else "absent"
    result = {
        "day": key.day, "block_id": block.id if block else block_id,
        "archive_status": status, "calendar_basis": basis,
        "calendar_id": calendar.id if calendar else None,
        "calendar_source": calendar.source if calendar else None,
        "calendar_label": calendar.label if calendar else None,
        "scheduled_minutes": len(scheduled) if scheduled is not None else None,
        "observed_candles": None if integrity_error else len(observed),
        "expected_missing_minutes": missing,
        "scheduled_closed_minutes": labels.count("scheduled_closed"),
        "unknown_minutes": labels.count("unknown"),
        "outside_schedule_minutes": outside,
        "calendar_conflict": outside > 0,
        "grid_coverage_pct": None if integrity_error else len(observed)*100/GRID,
        "scheduled_coverage_pct": (
            (len(scheduled)-missing)*100/len(scheduled) if scheduled and not integrity_error else None),
    }
    if include_intervals:
        result["intervals"] = _runs(labels, key)
    return result


def _latest(table, ins, start, end):
    return (sa.select(table, sa.func.row_number().over(
        partition_by=table.c.day, order_by=(table.c.published_at.desc(), table.c.id)
    ).label("rank")).where(*instrument_filter(table, ins), table.c.day >= start,
                           table.c.day < end).subquery())


class QualityService:
    def __init__(self, archive):
        self.archive = archive
        self.engine = archive.catalog.engine
        self.calendars = CalendarStore(self.engine)

    async def report(self, request: QualityRequest):
        total_days = (request.end_day-request.start_day).days
        start = min(request.end_day, request.start_day+timedelta(days=request.offset))
        end = min(start+timedelta(days=request.limit), request.end_day)
        latest_blocks = _latest(blocks, request.instrument, start, end)
        latest_calendars = _latest(calendars, request.instrument, start, end)
        # Latest source observation (not a cache reuse) is separate from the latest
        # published version; an empty refresh never erases an old block.
        latest_observations = (sa.select(days, sa.func.row_number().over(
            partition_by=days.c.day, order_by=(days.c.observed_at.desc().nulls_last(),
                                               jobs.c.created_at.desc(), jobs.c.id)
        ).label("rank")).select_from(days.join(jobs, days.c.job_id == jobs.c.id))
            .where(*instrument_filter(jobs, request.instrument), days.c.outcome.in_(("fetched", "empty")),
                   days.c.day >= start,
                   days.c.day < end).subquery())
        async with self.engine.connect() as conn:
            block_rows = {r["day"]: r for r in (await conn.execute(sa.select(latest_blocks)
                                                               .where(latest_blocks.c.rank == 1))).mappings()}
            calendar_rows = {r["day"]: r for r in (await conn.execute(sa.select(latest_calendars)
                                                               .where(latest_calendars.c.rank == 1))).mappings()}
            observations = {r["day"]: r for r in (await conn.execute(sa.select(latest_observations)
                                                               .where(latest_observations.c.rank == 1))).mappings()}
        result = []
        day = start
        while day < end:
            key = DayKey(day=day, instrument=request.instrument)
            calendar = calendar_from(calendar_rows[day]) if day in calendar_rows else None
            block = None
            integrity_error = False
            block_id = block_rows[day]["id"] if day in block_rows else None
            if block_id:
                try:
                    block = await self.archive.read(block_id)
                except (ArchiveIntegrityError, ArchiveNotFound):
                    integrity_error = True
            row = assess(key, block, calendar, integrity_error=integrity_error,
                         include_intervals=request.include_intervals, block_id=block_id)
            obs = observations.get(day)
            row["last_observation"] = ({k: obs[k] for k in (
                "job_id", "outcome", "block_id", "row_count", "duplicate_count", "observed_at")}
                if obs else None)
            if row["last_observation"] and row["last_observation"]["observed_at"] is not None:
                stamp = row["last_observation"]["observed_at"]
                row["last_observation"]["observed_at"] = (stamp.replace(tzinfo=UTC) if stamp.tzinfo is None else stamp.astimezone(UTC))
            result.append(row)
            day += DAY
        summary = {k: sum(row[k] or 0 for row in result) for k in (
            "observed_candles", "expected_missing_minutes", "scheduled_closed_minutes",
            "unknown_minutes", "outside_schedule_minutes")}
        summary.update(corrupt_days=sum(r["archive_status"] == "corrupt" for r in result),
                       absent_days=sum(r["archive_status"] == "absent" for r in result),
                       nominal_days=sum(r["calendar_basis"] == "nominal_continuous" for r in result),
                       unknown_calendar_days=sum(r["calendar_basis"] == "unknown" for r in result))
        return {"instrument": request.instrument, "total_days": total_days,
                "offset": request.offset, "page_days": len(result),
                "next_offset": request.offset+len(result) if end < request.end_day else None,
                "page_summary": summary, "days": result}

    async def block_report(self, block_id, calendar_id=None, *, include_intervals=True):
        entry = await self.archive.catalog.get(block_id)
        if calendar_id:
            calendar = await self.calendars.get(calendar_id)
        else:
            table = _latest(calendars, entry.key.instrument, entry.key.day, entry.key.day+DAY)
            async with self.engine.connect() as conn:
                row = (await conn.execute(sa.select(table).where(table.c.rank == 1))).mappings().one_or_none()
            calendar = calendar_from(row) if row else None
        if calendar is not None and calendar.key != entry.key:
            raise ValueError("Calendar does not match archive block")
        try:
            block = await self.archive.read(block_id)
        except (ArchiveIntegrityError, ArchiveNotFound):
            return assess(entry.key, None, calendar, integrity_error=True, block_id=block_id,
                          include_intervals=include_intervals)
        return assess(entry.key, block, calendar, include_intervals=include_intervals)
