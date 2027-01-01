import asyncio
from contextlib import asynccontextmanager
from pathlib import Path
from tempfile import TemporaryDirectory

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import FileResponse
from starlette.background import BackgroundTask

from app.market_data.archive import HEX_ID, ArchiveIntegrityError, ArchiveNotFound
from app.market_data.archive_http import call, service
from app.market_data.archive_jobs import DownloadRequest
from app.market_data.datasets import DatasetStore
from app.market_data.dataset_transfer import (
    MAX_BUNDLE_BYTES, BundleError, BundleTooLarge, DatasetTransfer, io,
)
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

@asynccontextmanager
async def transfer_slot(request):
    state = request.app.state
    if not hasattr(state, "dataset_transfer_lock"):
        state.dataset_transfer_lock = asyncio.Lock()
    lock = state.dataset_transfer_lock
    if lock.locked():
        raise HTTPException(429, "Another dataset transfer is in progress")
    async with lock:
        try:
            yield
        except BundleTooLarge as exc:
            raise HTTPException(413, str(exc)) from exc
        except BundleError as exc:
            raise HTTPException(422, str(exc)) from exc
        except ArchiveIntegrityError as exc:
            raise HTTPException(409, str(exc)) from exc
        except ArchiveNotFound as exc:
            raise HTTPException(404, str(exc)) from exc
        except OSError as exc:
            raise HTTPException(503, "Unable to access dataset transfer storage") from exc


def transfer_directory(transfer):
    root = transfer.archive.directory / ".transfers"
    root.mkdir(exist_ok=True)
    return TemporaryDirectory(prefix="dataset-", dir=root)


@router.get("/{dataset_id}/export")
async def export_dataset(request: Request, dataset_id: str):
    if not HEX_ID.fullmatch(dataset_id):
        raise HTTPException(422, "Invalid dataset ID")
    transfer = DatasetTransfer(store(request))
    async with transfer_slot(request):
        temporary = transfer_directory(transfer)
        try:
            path = Path(temporary.name) / "dataset.zip"
            await call(transfer.export(dataset_id, path))
            return FileResponse(path, filename=f"zergs-dataset-{dataset_id}.zip",
                                media_type="application/zip", headers={"Cache-Control": "no-store"},
                                background=BackgroundTask(temporary.cleanup))
        except BaseException:
            temporary.cleanup()
            raise


@router.post("/import")
async def import_dataset(request: Request):
    if request.headers.get("content-type", "").split(";")[0].strip().lower() != "application/zip":
        raise HTTPException(415, "Send the ZIP file as application/zip request body")
    length = request.headers.get("content-length")
    if length is not None:
        if not length.isascii() or not length.isdecimal() or len(length) > 20:
            raise HTTPException(400, "Invalid Content-Length")
        if int(length) > MAX_BUNDLE_BYTES:
            raise HTTPException(413, "Dataset ZIP exceeds 512 MiB")
    transfer = DatasetTransfer(store(request))
    async with transfer_slot(request):
        with transfer_directory(transfer) as temporary:
            path = Path(temporary) / "upload.zip"
            staging = Path(temporary) / "staging"
            staging.mkdir()
            total = 0
            with path.open("xb") as stream:
                async for chunk in request.stream():
                    total += len(chunk)
                    if total > MAX_BUNDLE_BYTES:
                        raise BundleTooLarge("Dataset ZIP exceeds 512 MiB")
                    await io(stream.write, chunk)
            if length is not None and total != int(length):
                raise BundleError("Upload size differs from Content-Length")
            return await call(transfer.import_zip(path, staging))
