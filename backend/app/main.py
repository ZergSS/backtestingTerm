import asyncio
import logging
from time import monotonic
from contextlib import asynccontextmanager, suppress
from datetime import UTC, datetime, timedelta
from dataclasses import replace
import os
import re
import ssl

import certifi

import httpx

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import JSONResponse, Response
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import create_async_engine

from app.config import Settings
from app.trading import AccountConfig, OrderRequest, ProtectionLevels, RiskTier
from app.risk_preview import RiskPreviewRequest, preview
from app.statistics import report
from app.statistics_export import export_csv
from pydantic import AwareDatetime, BaseModel, Field
from decimal import Decimal
from app.cache.candles import CandleCache
from app.cache.parquet import ParquetCache
from app.market_data.loader import HistoryLoader
from app.market_data.delta import DeltaArchive, DeltaRequest, calculate_delta
from app.market_data.archive import ArchiveStore, ArchiveNotFound, ArchiveIntegrityError
from app.market_data.dataset_http import router as dataset_router
from app.market_data.datasets import DatasetStore, DatasetReader
from app.backtest.data import InstrumentKey, validate_account_settings
from app.market_data.archive_jobs import DownloadStore, DownloadService
from app.market_data.archive_http import router as archive_router
from app.market_data.quality_http import router as quality_router
from app.market_data.inventory_http import router as inventory_router
from app.models.market import Exchange, Timeframe
from app.providers.base import ProviderError
from app.providers.bybit import BybitProvider
from app.providers.bybit_risk import historical_risk, validate_marks
from app.providers.moex import MoexProvider
from app.providers.network import ReliableTransport, RequestPacer, bybit_verify
from app.replay.clock import ClockState, VirtualClock
from app.replay.engine import ReplayEngine
from app.replay.warmup import WARMUP_BARS, recent_closed, replay_context, history_begin
from app.replay.sessions import CreateReplay, ReplayCommand, SessionRegistry, apply_command, replay_deadline, engine_call
from app.strategies.http import call as strategy_call, router as strategy_router
from app.python_projects_proxy import router as python_projects_router
from app.strategies.service import StrategyService
from app.strategies.store import StrategyStore
from app.strategies.models import RunRequest, VisualDraft, PythonDraft
from app.replay.strategy import AttachStrategy, attach_visual, attach_python
from app.replay.python_runtime import ReplayPythonRuntime, replay_socket, replay_python_available
from app.strategies.isolated.protocol import SandboxError
from app.backtest.runner import BacktestCancelled
from app.backtest.preparation import prepare_backtest_input



@asynccontextmanager
async def lifespan(app: FastAPI):
    app.state.db = create_async_engine(Settings().database_url, pool_pre_ping=True, connect_args={"timeout": 5})
    app.state.replays = SessionRegistry()
    cache_directory = os.getenv("HISTORY_CACHE_DIR")
    app.state.delta_archive = DeltaArchive(os.path.join(cache_directory,"delta-v1") if cache_directory else None)
    app.state.pacers = {Exchange.BYBIT: RequestPacer(0.2), Exchange.MOEX: RequestPacer(0.5)}
    directory = os.getenv("HISTORY_CACHE_DIR")
    app.state.history = HistoryLoader(
        CandleCache(), disk=ParquetCache(directory) if directory else None,
    )
    archive_directory = os.getenv("HISTORY_ARCHIVE_DIR")
    app.state.market_archive = ArchiveStore(app.state.db, archive_directory) if archive_directory else None
    app.state.history.archive = app.state.market_archive
    app.state.strategy_service = StrategyService(
        StrategyStore(app.state.db), lambda body: prepare_strategy_run(app, body),
        broker_socket=os.getenv("STRATEGY_BROKER_SOCKET"),
        manager_socket=os.getenv("STRATEGY_MANAGER_SOCKET"),
        broker_health=os.getenv("STRATEGY_BROKER_HEALTH_FILE"),
    )
    app.state.strategy_service.start()
    app.state.archive_downloads = None
    if app.state.market_archive is not None:
        app.state.archive_downloads = DownloadService(
            DownloadStore(app.state.db), app.state.market_archive,
            lambda key: fetch_archive_day(app, key))
        app.state.archive_downloads.start()
    try:
        yield
    finally:
        try:
            if app.state.archive_downloads is not None:
                await app.state.archive_downloads.stop()
            await app.state.delta_archive.close()
            await app.state.replays.close_all()
            await app.state.strategy_service.stop()
        finally:
            await app.state.db.dispose()


app = FastAPI(title="backtestingTerm", version="0.1.0", lifespan=lifespan)
app.include_router(strategy_router)
app.include_router(python_projects_router)
app.include_router(archive_router)
app.include_router(quality_router)
app.include_router(inventory_router)
app.include_router(dataset_router)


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
    async with bybit_client(request.app) as client:
        try:
            return await BybitProvider(client).get_instruments(market)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        except ProviderError as exc:
            raise HTTPException(502, str(exc)) from exc


async def frozen_reader(app, archive_dataset_id):
    archive = getattr(app.state, "market_archive", None)
    worker = getattr(app.state, "archive_downloads", None)
    if archive is None or worker is None:
        raise ValueError("Permanent archive is not configured")
    try:
        manifest = await DatasetStore(archive, worker.store).get(archive_dataset_id)
        return DatasetReader(archive, manifest)
    except (ArchiveNotFound, ArchiveIntegrityError) as exc:
        raise ValueError(str(exc)) from exc


async def frozen_chart(request, archive_dataset_id, exchange, market, symbol, timeframe, start, end):
    try:
        reader = await frozen_reader(request.app, archive_dataset_id)
        reader.validate(InstrumentKey(exchange=exchange, market=market, symbol=symbol), start, end)
        return await until_disconnect(request, reader.aggregate(start, end, timeframe))
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    except ProviderError as exc:
        raise HTTPException(409, str(exc)) from exc


@app.get("/api/market/bybit/candles")
async def bybit_candles(
    request: Request, symbol: str, timeframe: Timeframe, start: datetime, end: datetime,
    market: str = "linear", archive_dataset_id: str | None = Query(None, pattern=r"^[a-f0-9]{64}$"),
):
    if archive_dataset_id:
        return await frozen_chart(request, archive_dataset_id, Exchange.BYBIT, market, symbol, timeframe, start, end)
    async with bybit_client(request.app) as client:
        try:
            return await until_disconnect(request, request.app.state.history.load(
                BybitProvider(client), Exchange.BYBIT, market, symbol, timeframe, start, end,
            ))
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        except ProviderError as exc:
            raise HTTPException(502, str(exc)) from exc


def bybit_client(app: FastAPI, timeout=20) -> httpx.AsyncClient:
    try:
        verify = bybit_verify()
    except ValueError as exc:
        raise HTTPException(503, str(exc)) from exc
    return httpx.AsyncClient(
        base_url="https://api.bybit.com", timeout=timeout,
        transport=ReliableTransport(app.state.pacers[Exchange.BYBIT], verify=verify),
    )


def moex_client(request: Request) -> httpx.AsyncClient:
    return moex_client_for_app(request.app)


def moex_client_for_app(app: FastAPI) -> httpx.AsyncClient:
    bundle = os.getenv("MOEX_CA_BUNDLE")
    try:
        context = ssl.create_default_context(cafile=certifi.where())
        if bundle:
            context.load_verify_locations(cafile=bundle)
    except (OSError, ssl.SSLError) as exc:
        raise HTTPException(503, "MOEX CA bundle is missing or invalid") from exc
    return httpx.AsyncClient(
        base_url="https://iss.moex.com", timeout=30,
        transport=ReliableTransport(app.state.pacers[Exchange.MOEX], verify=context),
        follow_redirects=False,
    )


async def fetch_archive_day(app: FastAPI, key):
    # Direct canonical day request: refresh must not read the temporary cache.
    instrument = key.instrument
    try:
        client = (moex_client_for_app(app) if instrument.exchange == Exchange.MOEX
                  else bybit_client(app, timeout=30))
    except HTTPException as exc:
        raise ValueError(str(exc.detail)) from exc
    async with client:
        provider = MoexProvider(client) if instrument.exchange == Exchange.MOEX else BybitProvider(client)
        return await provider.get_candles(instrument.market, instrument.symbol,
                                          instrument.base_timeframe, key.start, key.end)


async def prepare_strategy_run(app: FastAPI, body: RunRequest):
    instrument=body.instrument
    if body.archive_dataset_id:
        reader = await frozen_reader(app, body.archive_dataset_id)
        return await prepare_backtest_input(
            reader, None, instrument=instrument, warmup_start=body.warmup_start,
            start=body.start, end=body.end, config=body.config)
    try:
        client = (moex_client_for_app(app) if instrument.exchange == Exchange.MOEX
                  else bybit_client(app, timeout=30))
    except HTTPException as exc:
        raise ValueError(str(exc.detail)) from exc
    async with client:
        provider=MoexProvider(client) if instrument.exchange==Exchange.MOEX else BybitProvider(client)
        return await prepare_backtest_input(
            app.state.history,provider,instrument=instrument,warmup_start=body.warmup_start,
            start=body.start,end=body.end,config=body.config)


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
    market: str = "shares", archive_dataset_id: str | None = Query(None, pattern=r"^[a-f0-9]{64}$"),
):
    if archive_dataset_id:
        return await frozen_chart(request, archive_dataset_id, Exchange.MOEX, market, symbol, timeframe, start, end)
    async with moex_client(request) as client:
        try:
            return await until_disconnect(request, request.app.state.history.load(
                MoexProvider(client), Exchange.MOEX, market, symbol, timeframe, start, end,
            ))
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        except ProviderError as exc:
            raise HTTPException(502, str(exc)) from exc


@app.get("/api/market/{exchange}/indicator-history")
async def indicator_history(request: Request, exchange: Exchange, market: str,
                            symbol: str, timeframe: Timeframe, before: datetime,
                            archive_dataset_id: str | None = Query(None, pattern=r"^[a-f0-9]{64}$")):
    if before.utcoffset() is None or before > datetime.now(UTC):
        raise HTTPException(422, "Expected historical timezone-aware cutoff")
    if archive_dataset_id:
        try:
            reader = await frozen_reader(request.app, archive_dataset_id)
            if reader.instrument != InstrumentKey(exchange=exchange, market=market, symbol=symbol):
                raise ValueError("Instrument does not match frozen dataset")
            if before <= reader.start:
                return []
            if before > reader.end:
                raise ValueError("Indicator cutoff is outside frozen dataset")
            start = max(reader.start, history_begin(exchange, timeframe, before))
            if start >= before:
                return []
            return await until_disconnect(request, reader.aggregate(start, before, timeframe, limit=WARMUP_BARS))
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        except ProviderError as exc:
            raise HTTPException(409, str(exc)) from exc
    if timeframe == Timeframe.S30:
        return []  # archived 30-second history already comes from chart pages
    try:
        async with (moex_client(request) if exchange == Exchange.MOEX else bybit_client(request.app)) as client:
            provider = MoexProvider(client) if exchange == Exchange.MOEX else BybitProvider(client)
            async with request.app.state.history.limits[exchange]:
                return await until_disconnect(request,recent_closed(provider,exchange,market,symbol,timeframe,before))
    except ValueError as exc:
        raise HTTPException(422,str(exc)) from exc
    except ProviderError as exc:
        raise HTTPException(502,str(exc)) from exc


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


@app.post("/api/replay")
async def create_replay(request: Request, body: CreateReplay):
    if not body.start < body.end <= datetime.now(UTC):
        raise HTTPException(422, "Expected historical start < end <= now")
    if body.end > replay_deadline(body.start):
        raise HTTPException(422, "Replay interval must not exceed 24 calendar months (2 years)")
    base = Timeframe.S30 if body.timeframe == Timeframe.S30 else Timeframe.M1
    seconds = 30 if base == Timeframe.S30 else 60
    if body.start.second % seconds or body.start.microsecond:
        raise HTTPException(422, "Replay start must align with base interval")
    if base == Timeframe.S30:
        if body.exchange != Exchange.BYBIT or body.market != "linear" or not body.symbol.upper().endswith("USDT"):
            raise HTTPException(422, "30s supports Bybit USDT linear contracts only")
        today = datetime.now(UTC).replace(hour=0, minute=0, second=0, microsecond=0)
        if body.end > today:
            raise HTTPException(422, "30s replay ends at the last completed UTC day")
    first_end = min(body.end, body.start + timedelta(days=1))
    registry = request.app.state.replays
    try:
        registry.reserve()
    except RuntimeError as exc:
        raise HTTPException(429, str(exc)) from exc
    try:
        reader = None
        warmup = body.start - timedelta(days=2)
        if body.archive_dataset_id:
            if base != Timeframe.M1:
                raise ValueError("Frozen dataset supports 1m base only")
            reader = await frozen_reader(request.app, body.archive_dataset_id)
            reader.validate(InstrumentKey(exchange=body.exchange, market=body.market, symbol=body.symbol),
                            body.start, body.end)
            warmup = max(warmup, reader.start)
            minutes = await until_disconnect(request, reader.load(None, body.exchange, body.market,
                body.symbol, base, body.start, first_end))
            prior = (await until_disconnect(request, reader.load(None, body.exchange, body.market,
                body.symbol, base, warmup, body.start))) if warmup < body.start else []
        else:
            # Fixed minute history for reproducible replay. No future OHLC is returned.
            client = (moex_client(request) if body.exchange == Exchange.MOEX else
                      bybit_client(request.app))
            async with client:
                provider = MoexProvider(client) if body.exchange == Exchange.MOEX else BybitProvider(client)
                minutes = await until_disconnect(request, request.app.state.history.load(
                    provider, body.exchange, body.market, body.symbol, base,
                    body.start, first_end,
                ))
            # Keep the execution tape on the base resolution; higher-timeframe
            # warmup is separate and does not expand the execution tape by months.
            warmup = body.start - timedelta(days=2)
            async with (moex_client(request) if body.exchange == Exchange.MOEX else
                        bybit_client(request.app)) as warm_client:
                warm_provider = MoexProvider(warm_client) if body.exchange == Exchange.MOEX else BybitProvider(warm_client)
                prior = await until_disconnect(request, request.app.state.history.load(
                    warm_provider, body.exchange, body.market, body.symbol, base,
                    warmup, body.start,
                ))
        # Fetch a minute spanning a non-aligned start as part of the replay,
        # not as warmup; normal UI uses minute-aligned dates.
        engine = ReplayEngine(VirtualClock(body.start, body.end, body.speed),
                              body.exchange, body.timeframe, prior + minutes, base_seconds=seconds,
                              snapshot_limit=5000)
        engine.initialize_buffer(first_end)
        engine.stream_spec = body
        engine.dataset_reader = reader
        engine.warmup_start = warmup
        engine.stream_lock = asyncio.Lock()
        await prepare_replay_chart(request,engine,body.timeframe)
        engine.set_skip_gaps(body.skip_gaps)
        state = await engine_call(engine, engine.snapshot)
        return {"id": registry.add(engine), "state": state}
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    except ProviderError as exc:
        raise HTTPException(502, str(exc)) from exc
    finally:
        registry.loading -= 1


async def prepare_replay_chart(request,engine,timeframe):
    if engine.has_chart_context(timeframe):
        return
    base = Timeframe.S30 if engine.base_seconds==30 else Timeframe.M1
    if timeframe==Timeframe.S30 and base!=Timeframe.S30:
        raise ValueError("Restart replay in 30s mode to use archived trades")
    reader = getattr(engine, "dataset_reader", None)
    if reader is not None:
        start = max(reader.start, history_begin(engine.exchange, timeframe, engine.clock.start))
        context = (await until_disconnect(request, reader.aggregate(start, engine.clock.start,
                   timeframe, context=True, limit=WARMUP_BARS+1))) if start < engine.clock.start else ()
        engine.install_chart_context(timeframe, context)
        return
    rows = engine.prestart_rows()
    if timeframe==base and (timeframe==Timeframe.S30 or len(rows)>=WARMUP_BARS):
        return  # full original base tape is already available
    spec=engine.stream_spec
    async with (moex_client(request) if spec.exchange==Exchange.MOEX else bybit_client(request.app)) as client:
        provider=MoexProvider(client) if spec.exchange==Exchange.MOEX else BybitProvider(client)
        async with request.app.state.history.limits[spec.exchange]:
            context=await until_disconnect(request,replay_context(
                provider,spec.exchange,spec.market,spec.symbol,timeframe,engine.clock.start,
                rows,engine.warmup_start,engine.base_seconds))
    engine.install_chart_context(timeframe,context)


def replay_engine(request: Request, session_id: str):
    try:
        return request.app.state.replays.get(session_id)
    except KeyError as exc:
        raise HTTPException(404, "Replay session expired or not found") from exc


@app.get("/api/replay/{session_id}")
async def replay_state(request: Request, session_id: str,
                       revision: int | None = None, last_open: datetime | None = None):
    engine = replay_engine(request, session_id)
    async with engine.stream_lock:
        state = await engine_call(engine, engine.snapshot)
        if (state.clock.state == "playing" and
                engine.buffered_until - state.clock.current <= timedelta(hours=4)):
            schedule_replay_extension(request.app,engine)
            state = await engine_call(engine, engine.snapshot)
        return replay_delta(state, revision, last_open)


def replay_delta(state, revision, last_open):
    # A client cursor is explicit, so aborted polls cannot lose updates.
    if revision != state.revision or last_open is None or last_open.utcoffset() is None:
        return {"state": state, "reset": True}
    if not state.bars or not any(bar.candle.open_time == last_open for bar in state.bars):
        return {"state": state, "reset": True}
    # Include the last known bar: its OHLCV may still be forming.
    return {"state": replace(state, bars=tuple(
        bar for bar in state.bars if bar.candle.open_time >= last_open
    )), "reset": False}


@app.post("/api/replay/{session_id}/command")
async def replay_command(request: Request, session_id: str, body: ReplayCommand):
    try:
        engine = replay_engine(request, session_id)
        # Explicit stepping may need new data; await the shared prefetch
        # OUTSIDE the lock so polling and cancellation remain responsive.
        if body.action in ("step", "step_bar"):
            async with engine.stream_lock:
                state=await engine_call(engine, engine.snapshot)
                task=schedule_replay_extension(request.app,engine,force=True) if (
                    engine.buffered_until-state.clock.current<=timedelta(hours=4)) else None
            if task is not None:
                await asyncio.shield(task)
        async with engine.stream_lock:
            if body.action == "timeframe" and body.timeframe is not None:
                # A remote clock may have reached the wall-clock end before
                # processing its backlog. Determine playback state from
                # committed progress, not the unprocessed clock sample.
                playing = (await engine_call(engine, engine.snapshot)).clock.state == "playing"
                await engine_call(engine, engine.pause)
                try:
                    await prepare_replay_chart(request,engine,body.timeframe)
                    result = await engine_call(engine, apply_command, engine, body)
                finally:
                    if playing and not engine.strategy_error:
                        resumed=await engine_call(engine, engine.play)
                return resumed if playing and not engine.strategy_error else result
            if body.action in ("step","step_bar") and engine.buffer_error and (
                    engine.clock.snapshot().current>=engine.buffered_until and engine.buffered_until<engine.clock.end):
                raise HTTPException(502,engine.buffer_error)
            result=await engine_call(engine, apply_command, engine, body)
            if body.action=="play" and engine.buffered_until-result.clock.current<=timedelta(hours=4):
                schedule_replay_extension(request.app,engine,force=True)
                result=await engine_call(engine, engine.snapshot)
            return result
    except ProviderError as exc:
        raise HTTPException(502,str(exc)) from exc
    except (ValueError, RuntimeError) as exc:
        raise HTTPException(422, str(exc)) from exc


@app.delete("/api/replay/{session_id}")
async def delete_replay(request: Request, session_id: str):
    request.app.state.replays.delete(session_id)
    return {"deleted": True}


def schedule_replay_extension(app: FastAPI,engine: ReplayEngine, *, force=False):
    """Single background fetch per session. Called with stream_lock held."""
    if engine.buffered_until>=engine.clock.end:
        return None
    if engine.buffer_task is not None and not engine.buffer_task.done():
        return engine.buffer_task
    if not force and monotonic()<engine.buffer_retry_at:
        return None
    engine.buffer_error=None
    engine.buffer_task=asyncio.create_task(extend_replay(app,engine))
    return engine.buffer_task


async def extend_replay(app: FastAPI, engine: ReplayEngine):
    """Fetch one verified day without holding the replay session lock."""
    begin=engine.buffered_until
    end=min(engine.clock.end,begin+timedelta(days=1))
    if begin>=end:
        return
    spec=engine.stream_spec
    account=engine.trading
    need_risk=account is not None and account.config.historical_risk
    marks,funding={},{}
    try:
        reader = getattr(engine, "dataset_reader", None)
        if reader is not None:
            if need_risk:
                raise ValueError("Frozen dataset contains OHLCV only; historical risk unavailable")
            rows = await reader.load(None, spec.exchange, spec.market, spec.symbol, Timeframe.M1, begin, end)
        else:
            async with (moex_client_for_app(app) if spec.exchange==Exchange.MOEX else bybit_client(app)) as client:
                provider=MoexProvider(client) if spec.exchange==Exchange.MOEX else BybitProvider(client)
                rows=await app.state.history.load(provider,spec.exchange,spec.market,spec.symbol,
                    Timeframe.S30 if engine.base_seconds==30 else Timeframe.M1,begin,end)
                if need_risk:
                    marks,funding=await historical_risk(provider,spec.symbol.upper(),begin,end)
                    validate_marks(marks,begin,end)
                    if any(t not in marks for t in funding):
                        raise ProviderError("Missing Mark Price at funding timestamp")
        async with engine.stream_lock:
            if engine.buffered_until!=begin:
                return
            current=engine.trading
            # The account could have been reset or initialized during I/O.
            # Do not publish a page without risk data required by the new account.
            if current is not None and current.config.historical_risk and (
                    current is not account or not need_risk):
                return
            engine.append_history(rows,end)
            if current is not None and current is account and need_risk:
                current.risk_marks.update(marks)
                current.risk_funding.update(funding)
            engine.buffer_error=None
            engine.buffer_retry_at=0.0
    except asyncio.CancelledError:
        raise
    except (ProviderError,HTTPException,ValueError,OSError) as exc:
        engine.buffer_error=str(exc.detail if isinstance(exc,HTTPException) else exc)
        engine.buffer_retry_at=monotonic()+3
    except Exception:
        logging.getLogger(__name__).exception("Replay background history fetch failed")
        engine.buffer_error="Не удалось подгрузить историю; повторная попытка"
        engine.buffer_retry_at=monotonic()+3


from app.indicators import IchimokuRequest, ichimoku
from app.technical.api import IndicatorRequest, calculate_indicators


@app.post("/api/indicators/calculate")
def calculate_technical_indicators(body: IndicatorRequest):
    try:
        return calculate_indicators(body)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc


@app.post("/api/indicators/delta")
async def calculate_trade_delta(body: DeltaRequest, request: Request):
    try:
        return await calculate_delta(body,request.app.state.delta_archive)
    except ValueError as exc:
        raise HTTPException(422,str(exc)) from exc


@app.get("/api/indicators/delta/progress")
async def delta_progress(request: Request, symbol: str = Query(pattern=r"^[A-Z0-9]+USDT$",max_length=40)):
    return {"days":request.app.state.delta_archive.status(symbol)}


@app.post("/api/indicators/ichimoku")
def calculate_ichimoku(body: IchimokuRequest):
    try:
        return ichimoku(body)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc


def trading_replay(request: Request, session_id: str):
    engine = replay_engine(request, session_id)
    spec = engine.stream_spec
    if spec.exchange == Exchange.MOEX and spec.market in ("shares", "futures"):
        return engine
    if spec.exchange != Exchange.BYBIT or not ((spec.market in ("linear","spot") and spec.symbol.upper().endswith("USDT")) or (spec.market == "inverse" and spec.symbol.upper().endswith("USD"))):
        raise HTTPException(422, "Paper trading supports Bybit USDT linear/spot and USD inverse perpetual markets")
    return engine


async def instrument_limits(request, engine):
    if getattr(engine, "dataset_reader", None) is not None:
        if engine.trading is None:
            raise HTTPException(409, "Offline archive contains OHLCV only. Enter scenario instrument settings; live specifications are disabled.")
        config = engine.trading.config
        fields = ("price_step", "quantity_step", "min_quantity", "min_notional", "max_leverage",
                  "leverage_step", "contract_margin", "tick_value", "min_price", "max_price",
                  "max_quantity", "max_market_quantity")
        return {name: getattr(config, name) for name in fields}
    return await current_instrument_limits(request,engine.stream_spec)


async def current_instrument_limits(request,instrument):
    if instrument.exchange == Exchange.MOEX:
        async with moex_client(request) as client:
            try:
                provider = MoexProvider(client)
                if instrument.market == "futures":
                    return await provider.futures_limits(instrument.symbol)
                return await provider.share_limits(instrument.symbol)
            except ProviderError as exc:
                raise HTTPException(502, str(exc)) from exc
    async with bybit_client(request.app) as client:
        try:
            result = await BybitProvider(client)._get("/v5/market/instruments-info",
                {"category": instrument.market, "symbol": instrument.symbol.upper()})
            row = next(r for r in result["list"] if r["symbol"] == instrument.symbol.upper())
            if instrument.market == "inverse" and row.get("contractType") != "InversePerpetual":
                raise ValueError("Only inverse perpetual contracts are supported")
            lot, price = row["lotSizeFilter"], row["priceFilter"]
            leverage = row.get("leverageFilter", {})
            def positive(value):
                n = Decimal(str(value))
                return n if n.is_finite() and n > 0 else None
            if instrument.market == "spot":
                return dict(quantity_step=positive(lot["basePrecision"]),
                    min_quantity=positive(lot.get("minOrderQty") or lot["basePrecision"]),
                    min_notional=positive(lot.get("minOrderAmt") or 0) or Decimal(0),
                    max_quantity=positive(lot.get("maxLimitOrderQty") or lot.get("maxOrderQty") or 0),
                    max_market_quantity=positive(lot.get("maxMarketOrderQty") or 0),
                    price_step=positive(price["tickSize"]), max_leverage=Decimal(1),
                    leverage_step=Decimal(1))
            return dict(quantity_step=positive(lot["qtyStep"]), min_quantity=positive(lot["minOrderQty"]),
                min_notional=positive(lot.get("minNotionalValue") or 0) or Decimal(0),
                max_quantity=positive(lot["maxOrderQty"]),
                max_market_quantity=positive(lot.get("maxMktOrderQty") or lot["maxOrderQty"]),
                price_step=positive(price["tickSize"]), min_price=positive(price["minPrice"]),
                max_price=positive(price["maxPrice"]), max_leverage=positive(leverage["maxLeverage"]),
                leverage_step=positive(leverage["leverageStep"]))
        except (ProviderError, KeyError, ValueError, ArithmeticError, StopIteration, TypeError) as exc:
            raise HTTPException(502, "Current instrument specification unavailable") from exc


@app.get("/api/market/instrument-specification")
async def instrument_specification(request: Request, exchange: Exchange, market: str,
                                   symbol: str=Query(min_length=1,max_length=128)):
    try:
        instrument=InstrumentKey(exchange=exchange,market=market,symbol=symbol)
        if not re.fullmatch(r"[A-Z0-9_.-]+",instrument.symbol):
            raise ValueError("Invalid instrument symbol")
    except ValueError as exc:
        raise HTTPException(422,"Unsupported instrument") from exc
    raw=await current_instrument_limits(request,instrument)
    # Futures use contract guarantee margin in Backtest, not exchange leverage.
    if instrument.market=="futures":
        raw={**raw,"max_leverage":Decimal(1)}
    fields={k:v for k,v in raw.items() if v is not None}
    try:
        if not all(k in fields for k in ("price_step","quantity_step","min_quantity","max_leverage")):
            raise ValueError("Missing essential instrument limits")
        config=AccountConfig.model_validate(fields)
        validate_account_settings(instrument,config)
    except ValueError as exc:
        raise HTTPException(502,"Incomplete or unsupported current specification") from exc
    return {"instrument":instrument.model_dump(mode="json"),"observed_at":datetime.now(UTC),
            "source":"current_exchange","fields":{k:str(v) for k,v in fields.items()}}


@app.get("/api/replay/{session_id}/trading/specification")
async def trading_specification(request: Request, session_id: str):
    return await instrument_limits(request, trading_replay(request, session_id))


@app.post("/api/replay/{session_id}/strategy")
async def attach_replay_strategy(request: Request, session_id: str, body: AttachStrategy):
    engine = trading_replay(request, session_id)
    async with engine.stream_lock:
        if replay_engine(request, session_id) is not engine:
            raise HTTPException(404, "Replay session expired or not found")
        # A lost response can be retried without resetting or rerunning the
        # strategy, even after playback or edits to the saved strategy.
        if engine.strategy_attach_request == body and engine.strategy_attachment is not None:
            return {"state": await engine_call(engine, engine.snapshot)}
        if engine.trading is not None:
            raise HTTPException(409, "Reset existing trading account first")
        clock = engine.clock.snapshot()
        if clock.current != clock.start or clock.state not in (ClockState.PAUSED, ClockState.STOPPED):
            raise HTTPException(409, "Attach strategy before starting replay")
        row = await strategy_call(request.app.state.strategy_service.store.get(body.strategy_id, body.revision))
        # Deletion/expiry may have occurred during the database await.
        if replay_engine(request, session_id) is not engine:
            raise HTTPException(404, "Replay session expired or not found")
        if row["archived"]:
            raise HTTPException(409, "Strategy is archived")
        try:
            if row["draft"]["kind"] == "visual":
                attach_visual(engine, body, VisualDraft.model_validate(row["draft"]))
            else:
                draft = PythonDraft.model_validate(row["draft"])
                if draft.engine != "sdk":
                    raise HTTPException(422, "Backtesting.py strategies support Backtest only")
                service = request.app.state.strategy_service
                if not replay_python_available(service):
                    raise HTTPException(503, "Python Replay broker unavailable")
                if draft.environment_image:
                    profile = next((p for p in service.environments() if p.image_id == draft.environment_image), None)
                    if (profile is None or profile.project_sha != draft.project_snapshot
                            or profile.project_module != draft.project_module or profile.project_class != draft.project_class
                            or profile.engine != draft.engine):
                        raise HTTPException(409, "Published Python environment unavailable or mismatched")
                if any(other.remote_runtime is not None for other, _ in request.app.state.replays.sessions.values()):
                    raise HTTPException(409, "Another Python Replay is active; reset or close it first")
                runtime = ReplayPythonRuntime(replay_socket(service), draft)
                engine.remote_runtime = runtime
                try:
                    await engine_call(engine, attach_python, engine, body, draft, runtime)
                    if replay_engine(request, session_id) is not engine:
                        raise HTTPException(404, "Replay session expired or not found")
                except BaseException:
                    runtime.abort()
                    engine.remote_runtime = None
                    if engine.strategy_execution is not None:
                        engine.reset_trading()
                    raise
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        except (SandboxError, BacktestCancelled) as exc:
            raise HTTPException(502, "Python Replay initialization failed: " + str(exc)[:300]) from exc
        return {"state": await engine_call(engine, engine.snapshot)}


@app.get("/api/replay/{session_id}/strategy/diagnostics")
async def replay_strategy_diagnostics(request: Request, session_id: str, as_of: AwareDatetime,
                                      after_events: int | None = Query(None, ge=0),
                                      after_samples: int | None = Query(None, ge=0),
                                      limit: int = Query(500, ge=1, le=1000)):
    engine = trading_replay(request, session_id)
    async with engine.stream_lock:
        if engine.diagnostics is None:
            raise HTTPException(409, "No active strategy")
        # No snapshot()/clock mutation/IPC here. Browser's chart watermark
        # prevents ahead-of-chart data from parallel account polling.
        result = engine.diagnostics.report(as_of, after_events, after_samples, limit)
        result["strategy_error"] = engine.strategy_error
        result["kind"] = engine.strategy_attachment.kind
        result["signal_timeframe"] = engine.strategy_attachment.signal_timeframe
        return result


@app.post("/api/replay/{session_id}/trading/account")
async def create_trading_account(request: Request, session_id: str, body: AccountConfig):
    engine = trading_replay(request, session_id)
    async with engine.stream_lock:
        if engine.trading is not None:
            raise HTTPException(409, "Account already initialized")
        await engine_call(engine, engine.pause)
        offline = getattr(engine, "dataset_reader", None) is not None
        if offline:
            required = {"price_step", "quantity_step", "min_quantity", "min_notional", "max_leverage"}
            if not required <= body.model_fields_set or body.price_step is None:
                raise HTTPException(422, "Offline account requires explicit scenario price/quantity steps, minimums and leverage")
            if body.historical_risk or body.use_risk_tiers or body.risk_tiers:
                raise HTTPException(422, "Offline archive does not include historical Mark/Funding or exchange risk tiers")
            try:
                validate_account_settings(engine.dataset_reader.instrument, body)
                if engine.stream_spec.market in ("spot", "futures") and body.max_leverage != 1:
                    raise ValueError("Spot and MOEX futures scenario leverage must be 1")
                if engine.stream_spec.market == "futures" and not {"contract_margin","tick_value"} <= body.model_fields_set:
                    raise ValueError("MOEX futures require explicit GO and tick value")
            except ValueError as exc:
                raise HTTPException(422, str(exc)) from exc
            limits = {}
        else:
            limits = await instrument_limits(request, engine)
        if engine.stream_spec.market == "spot" and (body.historical_risk or body.use_risk_tiers or body.margin_mode != "isolated" or body.funding_rate):
            raise HTTPException(422, "Spot does not support derivatives risk settings")
        if engine.stream_spec.market == "shares" and (body.historical_risk or body.use_risk_tiers or body.funding_rate):
            raise HTTPException(422, "MOEX shares use scenario margin without Bybit funding or risk tiers")
        if engine.stream_spec.market == "inverse" and (body.historical_risk or body.use_risk_tiers or body.margin_mode != "isolated" or body.funding_rate):
            raise HTTPException(422, "Inverse MVP supports isolated margin without funding or exchange risk tiers")
        if engine.stream_spec.market == "futures" and (body.historical_risk or body.use_risk_tiers or body.margin_mode != "isolated" or body.funding_rate):
            raise HTTPException(422, "MOEX futures use scenario guarantee margin")
        tiers = []
        if body.use_risk_tiers:
            async with bybit_client(request.app) as client:
                try:
                    result = await BybitProvider(client)._get("/v5/market/risk-limit",
                        {"category":"linear","symbol":engine.stream_spec.symbol.upper()})
                    tiers = [RiskTier(limit=row["riskLimitValue"], maintenance_rate=row["maintenanceMargin"],
                        deduction=row.get("mmDeduction") or 0, max_leverage=row["maxLeverage"])
                        for row in result["list"] if row["symbol"] == engine.stream_spec.symbol.upper()]
                    if not tiers:
                        raise ValueError("Empty risk tiers")
                except (ProviderError, ValueError, KeyError, TypeError) as exc:
                    raise HTTPException(502, "Current risk tiers unavailable") from exc
        config = AccountConfig.model_validate({**body.model_dump(), **limits, "risk_tiers":tiers})
        if config.historical_risk:
            if engine.base_seconds != 60:
                raise HTTPException(422, "Historical risk requires 1m base replay; use scenario mode for 30s")
            begin = engine.clock.snapshot().current.replace(second=0, microsecond=0)
            end = engine.buffered_until
            try:
                async with bybit_client(request.app) as client:
                    marks, funding = await until_disconnect(request, historical_risk(BybitProvider(client), engine.stream_spec.symbol.upper(), begin, end))
                validate_marks(marks, begin, end)
                if any(t not in marks for t in funding):
                    raise ProviderError("Missing Mark Price at funding timestamp")
            except ProviderError as exc:
                raise HTTPException(502, str(exc)) from exc
        engine.initialize_trading(config)
        if config.historical_risk:
            engine.trading.risk_marks.update(marks)
            engine.trading.risk_funding.update(funding)
        return engine.trading.snapshot()


@app.delete("/api/replay/{session_id}/trading/account")
async def reset_trading_account(request: Request, session_id: str):
    engine = trading_replay(request, session_id)
    async with engine.stream_lock:
        await engine_call(engine, engine.reset_trading)
        return {"deleted": True}


def active_account(engine):
    if engine.trading is None:
        raise HTTPException(409, "Initialize paper account first")
    return engine.trading


def manual_account(engine):
    if engine.strategy_execution is not None:
        raise HTTPException(409, "Manual orders disabled while strategy controls the account")
    return active_account(engine)


@app.get("/api/replay/{session_id}/trading")
async def trading_state(request: Request, session_id: str):
    engine = trading_replay(request, session_id)
    async with engine.stream_lock:
        account = active_account(engine)
        await engine_call(engine, engine.snapshot)
        return account.snapshot()


@app.get("/api/replay/{session_id}/trading/statistics")
async def trading_statistics(request: Request, session_id: str):
    engine = trading_replay(request, session_id)
    async with engine.stream_lock:
        account = active_account(engine)
        await engine_call(engine, engine.snapshot)
        # Exact risk across every sample, but materialize only chart points.
        # Full-resolution exports still use the default unsampled report.
        sample_count = len(engine.equity_history)
        stride = max(1, (sample_count+1999)//2000)
        result = report(account.trades, engine.equity_history, account.config.balance,
                        annual_periods=252 if engine.exchange == Exchange.MOEX else 365,
                        timezone="Europe/Moscow" if engine.exchange == Exchange.MOEX else "UTC",
                        curve_stride=stride)
        result["sample_count"] = sample_count
        return result


@app.get("/api/replay/{session_id}/trading/export/{kind}")
async def trading_export(request: Request, session_id: str, kind: str):
    if kind not in ("trades", "equity", "statistics"):
        raise HTTPException(422, "Unsupported export kind")
    engine = trading_replay(request, session_id)
    async with engine.stream_lock:
        account = active_account(engine)
        state = await engine_call(engine, engine.snapshot)
        spec = engine.stream_spec
        currency = ("RUB" if engine.exchange == Exchange.MOEX else
                    spec.symbol.upper()[:-3] if spec.market == "inverse" else "USDT")
        metadata = dict(exchange=engine.exchange.value, market=spec.market,
                        symbol=spec.symbol, currency=currency, as_of=state.clock.current)
        trades = [dict(t) for t in account.trades]
        points = tuple(engine.equity_history)
        initial = account.config.balance
    # Serialize a consistent snapshot outside the replay lock.
    payload = await asyncio.to_thread(export_csv, kind, trades, points, initial, metadata,
                                      252 if engine.exchange == Exchange.MOEX else 365,
                                      "Europe/Moscow" if engine.exchange == Exchange.MOEX else "UTC")
    return Response(payload, media_type="text/csv; charset=utf-8",
                    headers={"Content-Disposition": f'attachment; filename="{kind}.csv"',
                             "Cache-Control": "no-store"})


@app.post("/api/replay/{session_id}/trading/risk-preview")
async def risk_preview(request: Request, session_id: str, body: RiskPreviewRequest):
    engine = trading_replay(request, session_id)
    async with engine.stream_lock:
        account = active_account(engine)
        state = await engine_call(engine, engine.snapshot)
        if state.clock.state != "paused":
            raise HTTPException(422, "Pause replay before calculating risk")
        try:
            return preview(account, body, state.clock.current)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc


@app.post("/api/replay/{session_id}/trading/orders")
async def submit_paper_order(request: Request, session_id: str, body: OrderRequest):
    engine = trading_replay(request, session_id)
    async with engine.stream_lock:
        account = manual_account(engine)
        state = await engine_call(engine, engine.snapshot)
        if state.clock.state == "finished":
            raise HTTPException(422, "Replay has finished")
        try:
            account.submit(body, state.clock.current)
            return account.snapshot()
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc


@app.delete("/api/replay/{session_id}/trading/orders/{order_id}")
async def cancel_paper_order(request: Request, session_id: str, order_id: str):
    engine = trading_replay(request, session_id)
    async with engine.stream_lock:
        account = manual_account(engine)
        await engine_call(engine, engine.snapshot)
        try:
            account.cancel(order_id)
            return account.snapshot()
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc


class ClosePosition(BaseModel):
    position_id: str | None = None
    fraction: Decimal = Field(default=Decimal(1), gt=0, le=1)


@app.patch("/api/replay/{session_id}/trading/positions/{position_id}")
async def update_protection(request: Request, session_id: str, position_id: str, body: ProtectionLevels):
    engine = trading_replay(request, session_id)
    async with engine.stream_lock:
        account = manual_account(engine)
        state = await engine_call(engine, engine.snapshot)
        if state.clock.state == "finished":
            raise HTTPException(422, "Replay has finished")
        try:
            account.schedule_protection(position_id, body.stop_loss, body.take_profit, body.sl_mode, body.tp_mode, state.clock.current)
            return account.snapshot()
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc


@app.post("/api/replay/{session_id}/trading/close")
async def close_paper_position(request: Request, session_id: str, body: ClosePosition | None = None):
    engine = trading_replay(request, session_id)
    async with engine.stream_lock:
        account = manual_account(engine)
        state = await engine_call(engine, engine.snapshot)
        if state.clock.state == "finished":
            raise HTTPException(422, "Replay has finished")
        try:
            account.request_close(state.clock.current, body.position_id if body else None, body.fraction if body else Decimal(1))
            return account.snapshot()
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc


class AmendOrder(BaseModel):
    price: Decimal = Field(gt=0)


@app.patch("/api/replay/{session_id}/trading/orders/{order_id}")
async def amend_paper_order(request: Request, session_id: str, order_id: str, body: AmendOrder):
    engine = trading_replay(request, session_id)
    async with engine.stream_lock:
        account = manual_account(engine)
        state = await engine_call(engine, engine.snapshot)
        if state.clock.state == "finished":
            raise HTTPException(422, "Replay has finished")
        try:
            account.amend_order(order_id, body.price, state.clock.current)
            return account.snapshot()
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc


from app.screener import bybit_snapshot, moex_snapshot, technical_metrics


@app.get("/api/market/{exchange}/screener")
async def market_screener(request: Request, exchange: Exchange, market: str):
    try:
        client = (moex_client(request) if exchange == Exchange.MOEX else
                  bybit_client(request.app))
        async with client:
            return await until_disconnect(request, moex_snapshot(client, market) if exchange == Exchange.MOEX else bybit_snapshot(client, market))
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    except ProviderError as exc:
        raise HTTPException(502, str(exc)) from exc


class TechnicalScan(BaseModel):
    symbols: list[str] = Field(min_length=1, max_length=30)
    timeframe: Timeframe = Timeframe.H1
    as_of: datetime | None = None


@app.post("/api/market/{exchange}/screener/technical")
async def technical_scan(request: Request, exchange: Exchange, market: str, body: TechnicalScan):
    spans = {Timeframe.M5: 7, Timeframe.M15: 14, Timeframe.H1: 30,
             Timeframe.H4: 90, Timeframe.D1: 180}
    if body.timeframe not in spans:
        raise HTTPException(422, "Unsupported analysis timeframe")
    end = body.as_of or datetime.now(UTC)
    if end.utcoffset() is None or end > datetime.now(UTC):
        raise HTTPException(422, "Expected historical timezone-aware as_of")
    # Snap to minute for repeatable cache keys; loader excludes unfinished bars.
    end = end.replace(second=0, microsecond=0)
    start = end - timedelta(days=spans[body.timeframe])
    symbols = list(dict.fromkeys(s.strip().upper() for s in body.symbols))
    if any(not s or len(s)>40 for s in symbols):
        raise HTTPException(422, "Invalid symbol")
    client = (moex_client(request) if exchange == Exchange.MOEX else
              bybit_client(request.app))
    async with client:
        provider = MoexProvider(client) if exchange == Exchange.MOEX else BybitProvider(client)
        async def scan():
            result = {}
            for symbol in symbols:
                try:
                    rows = await request.app.state.history.load(provider, exchange, market, symbol, body.timeframe, start, end)
                    result[symbol] = technical_metrics([r for r in rows if r.close_time <= end][-250:])
                except (ProviderError, ValueError) as exc:
                    result[symbol] = {"error": str(exc)}
            return {"as_of": end, "timeframe": body.timeframe, "rows": result}
        return await until_disconnect(request, scan())


@app.post("/api/replay/{session_id}/trading/positions/{position_id}/breakeven")
async def position_breakeven(request: Request, session_id: str, position_id: str):
    engine = trading_replay(request, session_id)
    async with engine.stream_lock:
        account = manual_account(engine)
        state = await engine_call(engine, engine.snapshot)
        if state.clock.state != "paused":
            raise HTTPException(422, "Pause replay before moving stop")
        try:
            account.set_breakeven(position_id)
            return account.snapshot()
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc


class TrailingRequest(BaseModel):
    percent: Decimal | None = Field(default=None, gt=0, lt=100)


@app.patch("/api/replay/{session_id}/trading/positions/{position_id}/trailing")
async def update_trailing(request: Request, session_id: str, position_id: str, body: TrailingRequest):
    engine = trading_replay(request, session_id)
    async with engine.stream_lock:
        account = manual_account(engine)
        state = await engine_call(engine, engine.snapshot)
        if state.clock.state != "paused":
            raise HTTPException(422, "Pause replay before changing trailing stop")
        try:
            account.set_trailing(position_id, body.percent)
            return account.snapshot()
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
