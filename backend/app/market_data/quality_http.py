"""Quality reports and operator supplied calendar versions (local API)."""
from fastapi import APIRouter, HTTPException, Query, Request
from sqlalchemy.exc import SQLAlchemyError

from app.market_data.archive import HEX_ID, ArchiveIntegrityError, ArchiveNotFound
from app.market_data.archive_quality import CalendarBatch, QualityRequest, QualityService

router = APIRouter(prefix="/api/market/archive", tags=["archive-quality"])


def service(request):
    archive = getattr(request.app.state, "market_archive", None)
    if archive is None:
        raise HTTPException(503, "Permanent archive is not configured")
    return QualityService(archive)


async def call(operation):
    try:
        return await operation
    except ArchiveNotFound as exc:
        raise HTTPException(404, str(exc)) from exc
    except ArchiveIntegrityError as exc:
        raise HTTPException(409, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    except SQLAlchemyError as exc:
        raise HTTPException(503, "Archive database unavailable") from exc


@router.post("/calendars")
async def publish_calendar(request: Request, body: CalendarBatch):
    return {"calendar_ids": await call(service(request).calendars.publish(body))}


@router.get("/calendars/{calendar_id}")
async def calendar(request: Request, calendar_id: str):
    if not HEX_ID.fullmatch(calendar_id):
        raise HTTPException(422, "Invalid calendar ID")
    return await call(service(request).calendars.get(calendar_id))


@router.post("/quality")
async def quality(request: Request, body: QualityRequest):
    return await call(service(request).report(body))


@router.get("/quality/blocks/{block_id}")
async def block_quality(request: Request, block_id: str,
                        calendar_id: str | None = Query(None, pattern=r"^[a-f0-9]{64}$"),
                        include_intervals: bool = True):
    if not HEX_ID.fullmatch(block_id):
        raise HTTPException(422, "Invalid block ID")
    return await call(service(request).block_report(block_id, calendar_id,
                                                   include_intervals=include_intervals))
