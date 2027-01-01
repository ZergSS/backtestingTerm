from fastapi import APIRouter, HTTPException, Query, Request

from app.market_data.archive import HEX_ID, ArchiveIntegrityError, ArchiveNotFound
from app.market_data.archive_http import call, service
from app.market_data.archive_jobs import DownloadRequest
from app.market_data.datasets import DatasetStore
from app.providers.base import ProviderError

router = APIRouter(prefix="/api/market/archive/datasets", tags=["archive-datasets"])


def store(request):
    worker = service(request)
    return DatasetStore(request.app.state.market_archive, worker.store)


@router.post("", status_code=201)
async def create_dataset(request: Request, body: DownloadRequest):
    try:
        return await call(store(request).create(body))
    except (ArchiveIntegrityError, ProviderError) as exc:
        raise HTTPException(409, str(exc)) from exc


@router.get("")
async def list_datasets(request: Request, limit: int = Query(50, ge=1, le=100),
                        offset: int = Query(0, ge=0)):
    try:
        return await call(store(request).list(limit, offset))
    except ArchiveIntegrityError as exc:
        raise HTTPException(409, str(exc)) from exc


@router.get("/{dataset_id}")
async def get_dataset(request: Request, dataset_id: str):
    if not HEX_ID.fullmatch(dataset_id):
        raise HTTPException(422, "Invalid dataset ID")
    try:
        return await call(store(request).get(dataset_id))
    except ArchiveNotFound as exc:
        raise HTTPException(404, str(exc)) from exc
    except ArchiveIntegrityError as exc:
        raise HTTPException(409, str(exc)) from exc
