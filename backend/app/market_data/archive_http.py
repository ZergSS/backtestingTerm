"""Durable job-control API."""
from fastapi import APIRouter, HTTPException, Query, Request
from sqlalchemy.exc import IntegrityError, SQLAlchemyError

from app.market_data.archive_jobs import DownloadRequest, JobConflict, JobNotFound

router = APIRouter(prefix="/api/market/archive/jobs", tags=["archive-jobs"])


def service(request):
    result = getattr(request.app.state, "archive_downloads", None)
    if result is None:
        raise HTTPException(503, "Permanent archive is not configured")
    return result


async def call(operation):
    try:
        return await operation
    except JobNotFound as exc:
        raise HTTPException(404, str(exc)) from exc
    except JobConflict as exc:
        raise HTTPException(409, str(exc)) from exc
    except IntegrityError as exc:
        raise HTTPException(409, "Archive record is referenced or conflicts with another operation") from exc
    except SQLAlchemyError as exc:
        raise HTTPException(503, "Archive database unavailable") from exc


@router.post("", status_code=202)
async def create(request: Request, body: DownloadRequest):
    worker = service(request)
    row = await call(worker.store.create(body))
    worker.notify()
    return row


@router.get("")
async def list_jobs(request: Request, limit: int = Query(50, ge=1, le=100),
                    offset: int = Query(0, ge=0)):
    return await call(service(request).store.list(limit, offset))


@router.get("/{job_id}")
async def get(request: Request, job_id: str):
    return await call(service(request).store.get(job_id))


@router.get("/{job_id}/days")
async def results(request: Request, job_id: str, limit: int = Query(100, ge=1, le=1000),
                  offset: int = Query(0, ge=0)):
    return await call(service(request).store.results(job_id, limit, offset))


@router.post("/{job_id}/cancel")
async def cancel(request: Request, job_id: str):
    worker = service(request)
    row = await call(worker.store.cancel(job_id))
    worker.notify()
    return row


@router.post("/{job_id}/resume", status_code=202)
async def resume(request: Request, job_id: str):
    worker = service(request)
    row = await call(worker.store.resume(job_id))
    worker.notify()
    return row


@router.delete("/{job_id}", status_code=204)
async def delete_history(request: Request, job_id: str):
    await call(service(request).store.delete_history(job_id))
