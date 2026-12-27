import asyncio
from contextlib import asynccontextmanager, suppress
from datetime import datetime
import os
import ssl

import certifi

import httpx

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import create_async_engine

from app.config import Settings
from app.cache.candles import CandleCache
from app.cache.parquet import ParquetCache
from app.market_data.loader import HistoryLoader
from app.models.market import Exchange, Timeframe
from app.providers.base import ProviderError
from app.providers.bybit import BybitProvider
from app.providers.moex import MoexProvider
from app.providers.network import ReliableTransport, RequestPacer


@asynccontextmanager
async def lifespan(app: FastAPI):
    app.state.db = create_async_engine(Settings().database_url, pool_pre_ping=True)
    app.state.pacers = {Exchange.BYBIT: RequestPacer(0.2), Exchange.MOEX: RequestPacer(0.5)}
    directory = os.getenv("HISTORY_CACHE_DIR")
    app.state.history = HistoryLoader(
        CandleCache(), disk=ParquetCache(directory) if directory else None,
    )
    try:
        yield
    finally:
        await app.state.db.dispose()


app = FastAPI(title="backtestingTerm", version="0.1.0", lifespan=lifespan)


@app.get("/api/health")
def health():
    return {"status": "ok"}


@app.get("/api/ready")
async def ready(request: Request):
    try:
        async with request.app.state.db.connect() as connection:
            await connection.execute(text("SELECT 1"))
    except (SQLAlchemyError, OSError):
        return JSONResponse(status_code=503, content={"status": "database unavailable"})
    return {"status": "ready"}


@app.get("/api/market/options")
def market_options():
    return {"exchanges": list(Exchange), "timeframes": list(Timeframe)}


@app.get("/api/market/bybit/instruments")
async def bybit_instruments(request: Request, market: str = "linear"):
    async with httpx.AsyncClient(base_url="https://api.bybit.com", timeout=20,
                                 transport=ReliableTransport(request.app.state.pacers[Exchange.BYBIT])) as client:
        try:
            return await BybitProvider(client).get_instruments(market)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        except ProviderError as exc:
            raise HTTPException(502, str(exc)) from exc


@app.get("/api/market/bybit/candles")
async def bybit_candles(
    request: Request, symbol: str, timeframe: Timeframe, start: datetime, end: datetime,
    market: str = "linear",
):
    async with httpx.AsyncClient(base_url="https://api.bybit.com", timeout=20,
                                 transport=ReliableTransport(request.app.state.pacers[Exchange.BYBIT])) as client:
        try:
            return await until_disconnect(request, request.app.state.history.load(
                BybitProvider(client), Exchange.BYBIT, market, symbol, timeframe, start, end,
            ))
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        except ProviderError as exc:
            raise HTTPException(502, str(exc)) from exc


def moex_client(request: Request) -> httpx.AsyncClient:
    bundle = os.getenv("MOEX_CA_BUNDLE")
    try:
        context = ssl.create_default_context(cafile=certifi.where())
        if bundle:
            context.load_verify_locations(cafile=bundle)
    except (OSError, ssl.SSLError) as exc:
        raise HTTPException(503, "MOEX CA bundle is missing or invalid") from exc
    return httpx.AsyncClient(
        base_url="https://iss.moex.com", timeout=30,
        transport=ReliableTransport(request.app.state.pacers[Exchange.MOEX], verify=context),
        follow_redirects=False,
    )


@app.get("/api/market/moex/instruments")
async def moex_instruments(request: Request, market: str = "shares"):
    async with moex_client(request) as client:
        try:
            return await MoexProvider(client).get_instruments(market)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        except ProviderError as exc:
            raise HTTPException(502, str(exc)) from exc


@app.get("/api/market/moex/candles")
async def moex_candles(
    request: Request, symbol: str, timeframe: Timeframe, start: datetime, end: datetime,
    market: str = "shares",
):
    async with moex_client(request) as client:
        try:
            return await until_disconnect(request, request.app.state.history.load(
                MoexProvider(client), Exchange.MOEX, market, symbol, timeframe, start, end,
            ))
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        except ProviderError as exc:
            raise HTTPException(502, str(exc)) from exc


@app.get("/api/market/cache")
async def cache_stats(request: Request):
    return history_stats(request.app.state.history)


@app.delete("/api/market/cache")
async def cache_clear(request: Request):
    request.app.state.history.clear()
    return history_stats(request.app.state.history)


def history_stats(history):
    return {**history.cache.stats(), "disk": history.disk.stats() if history.disk else None}


async def until_disconnect(request: Request, operation):
    task = asyncio.create_task(operation)
    try:
        while not task.done():
            if await request.is_disconnected():
                raise HTTPException(499, "Client disconnected")
            await asyncio.wait({task}, timeout=0.25)
        return task.result()
    finally:
        if not task.done():
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task
