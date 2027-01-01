"""Portable, bounded ZIP of an immutable daily OHLCV selection.

Only known filenames, stored ZIP entries, and the canonical archive format are
accepted. All payloads are staged and verified before catalog mutation.
"""
import asyncio
import json
import os
import shutil
import stat
import struct
from contextlib import AsyncExitStack
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from hashlib import sha256
from pathlib import Path
from zipfile import ZIP_STORED, BadZipFile, ZipFile

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert

from app.market_data.archive import (
    HEX_ID, MAX_FILE_BYTES, SCHEMA_VERSION, ArchiveEntry, ArchiveIntegrityError,
    DayKey, _entry, _key_columns, blocks,
)
from app.market_data.archive_jobs import DownloadRequest
from app.market_data.archive_quality import CalendarDay, calendar_from, calendars, instrument_columns
from app.market_data.datasets import DatasetStore, datasets, identity, members

FORMAT = "zergs.history.dataset"
VERSION = 1
MAX_BUNDLE_BYTES = 512 * 1024**2
MAX_MANIFEST_BYTES = 4 * 1024**2
MAX_DAYS = 731
CHUNK = 1024**2
MANIFEST = "manifest.json"


class BundleError(ValueError):
    """Invalid or unsupported transfer archive."""


class BundleTooLarge(BundleError):
    pass


def stamp(value):
    # The disposable SQLite test dialect returns naive UTC timestamps.
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return value.astimezone(UTC).isoformat()


def parse_stamp(value):
    if not isinstance(value, str):
        raise BundleError("Expected timestamp string")
    result = datetime.fromisoformat(value)
    if result.utcoffset() is None or result > datetime.now(UTC) + timedelta(minutes=5):
        raise BundleError("Timestamp must be timezone-aware and not in the future")
    return result.astimezone(UTC)


def exact(value, keys, label):
    if not isinstance(value, dict) or set(value) != set(keys):
        raise BundleError(f"Unexpected {label} fields")
    return value


def check_id(value):
    if not isinstance(value, str) or not HEX_ID.fullmatch(value):
        raise BundleError("Invalid archive identifier")
    return value


def block_name(key):
    return "blocks/" + check_id(key) + ".parquet"


def no_duplicates(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise BundleError("Duplicate JSON key")
        result[key] = value
    return result


def no_constant(value):
    raise BundleError("Non-finite JSON value: " + value)


@dataclass(frozen=True)
class Bundle:
    raw: dict
    entries: tuple[ArchiveEntry, ...]
    schedule: tuple[tuple[CalendarDay, datetime], ...]
    created_at: datetime

    @property
    def dataset_id(self):
        return self.raw["dataset_id"]

    @property
    def manifest(self):
        return self.raw["dataset"]


def validate_manifest(raw):
    """Verify all identities, canonical fields, day relationships and coverage."""
    try:
        exact(raw, ("format", "version", "bundle_sha256", "dataset_id", "dataset",
                    "dataset_created_at", "blocks", "calendars"), "bundle")
        if raw["format"] != FORMAT or type(raw["version"]) is not int or raw["version"] != VERSION:
            raise BundleError("Unsupported dataset bundle format/version")
        digest = check_id(raw["bundle_sha256"])
        if identity({k: v for k, v in raw.items() if k != "bundle_sha256"}) != digest:
            raise BundleError("Bundle manifest checksum mismatch")
        manifest = exact(raw["dataset"], ("format_version", "instrument", "start_day", "end_day", "days"), "dataset")
        if type(manifest["format_version"]) is not int or manifest["format_version"] != 1:
            raise BundleError("Unsupported frozen dataset version")
        if identity(manifest) != check_id(raw["dataset_id"]):
            raise BundleError("Frozen dataset identity mismatch")
        period = DownloadRequest.model_validate({k: manifest[k] for k in ("instrument", "start_day", "end_day")})
        if (period.instrument.model_dump(mode="json") != manifest["instrument"]
                or period.start_day.isoformat() != manifest["start_day"]
                or period.end_day.isoformat() != manifest["end_day"]):
            raise BundleError("Noncanonical dataset period or instrument")
        day_count = (period.end_day - period.start_day).days
        records = manifest["days"]
        if not isinstance(records, list) or not 1 <= day_count <= MAX_DAYS or len(records) != day_count:
            raise BundleError("Dataset must contain exactly one entry per UTC day")
        if not isinstance(raw["blocks"], list) or len(raw["blocks"]) > day_count:
            raise BundleError("Unexpected block count")
        if not isinstance(raw["calendars"], list) or len(raw["calendars"]) > day_count:
            raise BundleError("Unexpected calendar count")
        entries, schedule = {}, {}
        for data in raw["blocks"]:
            entry = ArchiveEntry.model_validate(data)
            if (entry.model_dump(mode="json") != data or entry.schema_version != SCHEMA_VERSION
                    or entry.file_bytes > MAX_FILE_BYTES or entry.id in entries):
                raise BundleError("Invalid, unsupported or duplicate archive block metadata")
            if parse_stamp(data["published_at"]) < entry.key.end:
                raise BundleError("Block published before UTC day completed")
            entries[entry.id] = entry
        for data in raw["calendars"]:
            exact(data, ("id", "calendar", "published_at"), "calendar")
            calendar = CalendarDay.model_validate(data["calendar"])
            published = parse_stamp(data["published_at"])
            if (calendar.id != check_id(data["id"]) or calendar.id in schedule
                    or calendar.model_dump(mode="json") != data["calendar"] or published < calendar.key.end):
                raise BundleError("Invalid, duplicate or noncanonical calendar metadata")
            schedule[calendar.id] = (calendar, published)
        seen_blocks, seen_calendars = set(), set()
        for index, row in enumerate(records):
            exact(row, ("day", "block_id", "calendar_id", "row_count"), "day")
            day = period.start_day + timedelta(days=index)
            if row["day"] != day.isoformat() or type(row["row_count"]) is not int:
                raise BundleError("Dataset days are not ordered or canonical")
            key = DayKey(instrument=period.instrument, day=day)
            bid, cid = row["block_id"], row["calendar_id"]
            if bid is not None:
                entry = entries.get(check_id(bid))
                if entry is None or bid in seen_blocks or entry.key != key or entry.row_count != row["row_count"]:
                    raise BundleError("Block does not match dataset day")
                seen_blocks.add(bid)
            elif row["row_count"] != 0:
                raise BundleError("Closed day cannot have observed candles")
            if cid is not None:
                pair = schedule.get(check_id(cid))
                if pair is None or cid in seen_calendars or pair[0].key != key:
                    raise BundleError("Calendar does not match dataset day")
                if bid is None and pair[0].sessions:
                    raise BundleError("Missing block requires confirmed closed day")
                seen_calendars.add(cid)
            elif bid is None:
                raise BundleError("Missing block has no confirmed closed calendar")
        if seen_blocks != set(entries) or seen_calendars != set(schedule):
            raise BundleError("Unreferenced block or calendar metadata")
        created_at = parse_stamp(raw["dataset_created_at"])
        return Bundle(raw, tuple(entries.values()), tuple(schedule.values()), created_at)
    except BundleError:
        raise
    except (ValueError, TypeError, KeyError, OverflowError, RecursionError) as exc:
        raise BundleError("Invalid bundle manifest: " + str(exc)[:250]) from exc


async def io(fn, *args):
    """A cancelled request cannot release locks/delete staging under a live IO thread."""
    task = asyncio.create_task(asyncio.to_thread(fn, *args))
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        try:
            await task
        finally:
            raise


def _check_file(archive, path, entry):
    try:
        size, checksum = archive._physical(path)
        if size != entry.file_bytes or checksum != entry.file_sha256:
            raise BundleError(f"Physical checksum mismatch for day {entry.key.day}")
        block = archive._read_file(entry.key, entry.id, path=path)
        if len(block.candles) != entry.row_count:
            raise BundleError("Parquet row count differs from manifest")
    except ArchiveIntegrityError as exc:
        raise BundleError(str(exc)) from exc


def bounded_zip_directory(path):
    # v1 exports are single-volume, non-ZIP64, with no ZIP comment.
    # Limit the central directory before ZipFile allocates entry objects.
    length = path.stat().st_size
    if length < 22:
        raise BundleError("Truncated ZIP directory")
    with path.open("rb") as stream:
        stream.seek(-22, os.SEEK_END)
        magic, disk, first_disk, disk_count, count, size, offset, comment = struct.unpack(
            "<4s4H2LH", stream.read(22))
    if (magic != b"PK\x05\x06" or disk or first_disk or comment
            or disk_count != count or not 1 <= count <= MAX_DAYS+1
            or size > 1024**2 or offset+size != length-22):
        raise BundleError("Unsupported or oversized ZIP directory")


def stage_bundle(archive, zip_path, staging):
    """Validate all ZIP entries without extracting user-controlled paths."""
    if zip_path.stat().st_size > MAX_BUNDLE_BYTES:
        raise BundleTooLarge("Dataset ZIP exceeds 512 MiB")
    bounded_zip_directory(zip_path)
    try:
        with ZipFile(zip_path) as z:
            infos = z.infolist()
            if len(infos) > MAX_DAYS+1 or len(infos) != len({i.filename for i in infos}):
                raise BundleError("Too many or duplicate ZIP members")
            files = {i.filename: i for i in infos}
            if MANIFEST not in files:
                raise BundleError("Dataset ZIP missing manifest.json")
            for info in infos:
                mode = stat.S_IFMT(info.external_attr >> 16)
                if (info.orig_filename != info.filename or info.is_dir()
                        or mode not in (0, stat.S_IFREG) or info.flag_bits & 1
                        or info.compress_type != ZIP_STORED or info.compress_size != info.file_size):
                    raise BundleError("Unsupported ZIP member (only regular ZIP_STORED files allowed)")
                cap = MAX_MANIFEST_BYTES if info.filename == MANIFEST else MAX_FILE_BYTES
                if not 0 < info.file_size <= cap:
                    raise BundleTooLarge("ZIP member exceeds format size limit")
            if sum(i.file_size for i in infos) > MAX_BUNDLE_BYTES:
                raise BundleTooLarge("Unpacked dataset exceeds 512 MiB")
            with z.open(MANIFEST) as stream:
                raw = json.loads(stream.read(MAX_MANIFEST_BYTES+1),
                                 object_pairs_hook=no_duplicates, parse_constant=no_constant)
            bundle = validate_manifest(raw)
            expected = {MANIFEST, *(block_name(e.id) for e in bundle.entries)}
            if set(files) != expected:
                raise BundleError("ZIP contains missing or unexpected files")
            for entry in bundle.entries:
                name = block_name(entry.id)
                if files[name].file_size != entry.file_bytes:
                    raise BundleError("ZIP member size differs from block metadata")
                # Filename derived exclusively from the validated SHA-256 ID.
                path = staging / (entry.id + ".parquet")
                with z.open(name) as src, path.open("xb") as dst:
                    shutil.copyfileobj(src, dst, CHUNK)
                    dst.flush()
                    os.fsync(dst.fileno())
                _check_file(archive, path, entry)
            return bundle
    except BundleError:
        raise
    except (BadZipFile, ValueError, UnicodeError, RuntimeError, EOFError, RecursionError) as exc:
        raise BundleError("Malformed dataset ZIP: " + str(exc)[:200]) from exc


def write_bundle(archive, path, bundle):
    # Pinned dataset blocks cannot be removed or replaced by application writers.
    # Check the literal bytes which will be included in the exported ZIP.
    payload = json.dumps(bundle.raw, ensure_ascii=True, sort_keys=True,
                         separators=(",", ":"), allow_nan=False).encode()
    if len(payload) > MAX_MANIFEST_BYTES:
        raise BundleTooLarge("Dataset manifest exceeds 4 MiB")
    if len(payload)+sum(e.file_bytes for e in bundle.entries) > MAX_BUNDLE_BYTES:
        raise BundleTooLarge("Dataset ZIP exceeds 512 MiB")
    with ZipFile(path, "x", compression=ZIP_STORED) as z:
        z.writestr(MANIFEST, payload)
        for entry in bundle.entries:
            archive._verified(entry)
            with archive.path(entry.id).open("rb") as stream:
                data = stream.read(MAX_FILE_BYTES+1)
            if len(data) != entry.file_bytes or sha256(data).hexdigest() != entry.file_sha256:
                raise ArchiveIntegrityError("Archive changed during export")
            z.writestr(block_name(entry.id), data)
    if path.stat().st_size > MAX_BUNDLE_BYTES:
        raise BundleTooLarge("Dataset ZIP exceeds 512 MiB including ZIP headers")


def local_file(archive, incoming, staged, existing):
    """Reuse verified local bytes (even different valid encodings), never overwrite."""
    target = archive.path(incoming.id)
    if existing is not None:
        archive._verified(existing)
        if existing.key != incoming.key or existing.row_count != incoming.row_count:
            raise ArchiveIntegrityError("Existing block metadata differs")
        return existing
    if not target.exists():
        # Hard link the staged verified bytes, on the same Docker volume.
        try:
            os.link(staged, target)
        except FileExistsError:
            pass
    # A valid orphan may have another physical encoding of the same logical block.
    size, digest = archive._physical(target)
    block = archive._read_file(incoming.key, incoming.id)
    if len(block.candles) != incoming.row_count:
        raise ArchiveIntegrityError("Imported block row count differs")
    return incoming.model_copy(update={"file_bytes": size, "file_sha256": digest})


def sync_directory(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


class DatasetTransfer:
    def __init__(self, store: DatasetStore):
        self.store = store
        self.archive = store.archive
        self.engine = store.engine

    async def export(self, dataset_id, path):
        item = await self.store.get(dataset_id)
        manifest = {k: item[k] for k in ("format_version", "instrument", "start_day", "end_day", "days")}
        bid = [r["block_id"] for r in manifest["days"] if r["block_id"]]
        cid = [r["calendar_id"] for r in manifest["days"] if r["calendar_id"]]
        async with self.engine.connect() as conn:
            block_rows = {r["id"]: _entry(r) for r in (await conn.execute(
                sa.select(blocks).where(blocks.c.id.in_(bid)))).mappings()}
            cal_rows = {r["id"]: r for r in (await conn.execute(
                sa.select(calendars).where(calendars.c.id.in_(cid)))).mappings()}
        if set(block_rows) != set(bid) or set(cal_rows) != set(cid):
            raise ArchiveIntegrityError("Frozen dataset references missing block or calendar")
        raw = {"format": FORMAT, "version": VERSION, "dataset_id": dataset_id, "dataset": manifest,
               "dataset_created_at": stamp(item["created_at"]),
               "blocks": [block_rows[k].model_dump(mode="json") for k in bid],
               "calendars": [{"id": k, "calendar": calendar_from(cal_rows[k]).model_dump(mode="json"),
                              "published_at": stamp(cal_rows[k]["published_at"])} for k in cid]}
        raw["bundle_sha256"] = identity(raw)
        bundle = validate_manifest(raw)
        await io(write_bundle, self.archive, path, bundle)
        return bundle

    async def import_zip(self, zip_path, staging):
        bundle = await io(stage_bundle, self.archive, zip_path, staging)
        insert = {"postgresql": pg_insert, "sqlite": sqlite_insert}[self.engine.dialect.name]
        added_blocks = added_calendars = 0
        # The archive uses 256 stable stripes. Hold each unique stripe once
        # in deterministic order, then acquire queue mutation lock (same
        # ordering as explicit block deletion).
        stripes = {}
        for entry in bundle.entries:
            stripes.setdefault(entry.id[:2], entry.id)
        async with AsyncExitStack() as stack:
            for stripe in sorted(stripes):
                await stack.enter_async_context(self.archive.guard(stripes[stripe]))
            async with self.store.downloads.mutation() as conn:
                existing_dataset = (await conn.execute(sa.select(datasets).where(
                    datasets.c.id == bundle.dataset_id))).mappings().one_or_none()
                if existing_dataset is not None and self.store._checked(existing_dataset)["days"] != bundle.manifest["days"]:
                    raise ArchiveIntegrityError("Existing dataset differs from imported selection")
                for entry in bundle.entries:
                    row = (await conn.execute(sa.select(blocks).where(
                        blocks.c.id == entry.id))).mappings().one_or_none()
                    local = await io(local_file, self.archive, entry, staging / (entry.id + ".parquet"),
                                     _entry(row) if row is not None else None)
                    if row is None:
                        await conn.execute(blocks.insert().values(
                            **local.model_dump(exclude={"key"}), **_key_columns(local.key)))
                        added_blocks += 1
                await io(sync_directory, self.archive.directory)
                for calendar, published in bundle.schedule:
                    result = await conn.execute(insert(calendars).values(
                        id=calendar.id, **instrument_columns(calendar.key.instrument), day=calendar.key.day,
                        schedule=[s.model_dump() for s in calendar.sessions], source=calendar.source,
                        label=calendar.label, published_at=published
                    ).on_conflict_do_nothing(index_elements=[calendars.c.id]).returning(calendars.c.id))
                    added_calendars += result.scalar_one_or_none() is not None
                    row = (await conn.execute(sa.select(calendars).where(
                        calendars.c.id == calendar.id))).mappings().one()
                    if calendar_from(row) != calendar:
                        raise ArchiveIntegrityError("Existing calendar differs")
                if existing_dataset is None:
                    await conn.execute(datasets.insert().values(id=bundle.dataset_id,
                        manifest=bundle.manifest, created_at=bundle.created_at))
                    await conn.execute(members.insert(), [
                        {"dataset_id": bundle.dataset_id, "day": date.fromisoformat(row["day"]),
                         "block_id": row["block_id"], "calendar_id": row["calendar_id"]}
                        for row in bundle.manifest["days"]])
                else:
                    # Do not silently repair or weaken existing pin protection.
                    pins = (await conn.execute(sa.select(members).where(
                        members.c.dataset_id == bundle.dataset_id).order_by(members.c.day))).mappings()
                    actual = [{"day": r["day"].isoformat(), "block_id": r["block_id"],
                               "calendar_id": r["calendar_id"]} for r in pins]
                    expected = [{k: r[k] for k in ("day", "block_id", "calendar_id")}
                                for r in bundle.manifest["days"]]
                    if actual != expected:
                        raise ArchiveIntegrityError("Existing dataset pin references differ")
        return {"id": bundle.dataset_id, "bundle_sha256": bundle.raw["bundle_sha256"],
                "dataset_created": existing_dataset is None, "added_blocks": added_blocks,
                "reused_blocks": len(bundle.entries)-added_blocks, "added_calendars": added_calendars,
                "reused_calendars": len(bundle.schedule)-added_calendars,
                "days": len(bundle.manifest["days"]),
                "row_count": sum(r["row_count"] for r in bundle.manifest["days"])}
