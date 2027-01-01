"""Local archive manager inventory API."""
from datetime import date

from fastapi import APIRouter, HTTPException, Query, Request

from app.backtest.data import InstrumentKey
from app.market_data.archive import HEX_ID, ArchiveNotFound
from app.market_data.archive_http import call, service
from app.market_data.archive_inventory import InventoryService

router = APIRouter(prefix="/api/market/archive", tags=["archive-inventory"])


def inventory(request):
    worker = service(request)
    return InventoryService(request.app.state.market_archive, worker.store)


@router.get("/inventory")
async def list_instruments(request: Request, limit: int = Query(50, ge=1, le=100),
                           offset: int = Query(0, ge=0)):
    return await call(inventory(request).inventory(limit, offset))


@router.get("/blocks")
async def list_blocks(request: Request, exchange: str, market: str, symbol: str,
                      start_day: date, end_day: date,
                      limit: int = Query(100, ge=1, le=100),
                      offset: int = Query(0, ge=0)):
    try:
        instrument = InstrumentKey(exchange=exchange, market=market, symbol=symbol)
        if not start_day < end_day or len(instrument.symbol) > 128:
            raise ValueError("Invalid archive filter")
    except ValueError as exc:
        raise HTTPException(422, "Invalid archive filter") from exc
    return await call(inventory(request).versions(instrument, start_day, end_day, limit, offset))


@router.delete("/blocks/{block_id}")
async def remove_block(request: Request, block_id: str):
    if not HEX_ID.fullmatch(block_id):
        raise HTTPException(422, "Invalid archive ID")
    try:
        return await call(inventory(request).remove(block_id))
    except ArchiveNotFound as exc:
        raise HTTPException(404, str(exc)) from exc
