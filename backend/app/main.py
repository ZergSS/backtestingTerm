from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import create_async_engine

from app.config import Settings
from app.models.market import Exchange, Timeframe


@asynccontextmanager
async def lifespan(app: FastAPI):
    app.state.db = create_async_engine(Settings().database_url, pool_pre_ping=True)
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
