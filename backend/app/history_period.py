"""Shared online-history limit for manual Replay and Strategy Workbench."""
from calendar import monthrange
from datetime import UTC, datetime

MAX_HISTORY_MONTHS = 24


def history_deadline(start: datetime) -> datetime:
    """24 calendar months in UTC, including leap-day clamping."""
    if start.utcoffset() is None:
        raise ValueError("Expected timezone-aware start")
    start = start.astimezone(UTC)
    year, month = divmod(start.year * 12 + start.month - 1 + MAX_HISTORY_MONTHS, 12)
    month += 1
    return start.replace(year=year, month=month,
                         day=min(start.day, monthrange(year, month)[1]))


def validate_online_period(warmup_start: datetime, start: datetime, end: datetime,
                           *, now: datetime | None = None):
    now = datetime.now(UTC) if now is None else now
    if not warmup_start <= start < end:
        raise ValueError("Expected warmup_start <= start < end")
    if end > now:
        raise ValueError("Use historical dates; end must not be in the future")
    if end > history_deadline(warmup_start):
        raise ValueError("Trading plus warmup must be within 24 calendar months (2 years)")
