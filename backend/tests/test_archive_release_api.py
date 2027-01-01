"""Full receipt smoke through a real ASGI API on a disposable SQLite catalog."""
from contextlib import asynccontextmanager
from datetime import date
from types import SimpleNamespace
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.main import app, prepare_strategy_run
from app.market_data.archive import DayKey
from app.market_data.release_acceptance import prepare, verify
from app.replay.sessions import SessionRegistry
from app.strategies.service import StrategyService
from app.strategies.store import StrategyStore, metadata as strategy_metadata
from test_archive_downloads import setup, request
from test_market_archive import candle


def test_receipt_against_real_archive_api(tmp_path):
    initialized = False

    @asynccontextmanager
    async def lifespan(api):
        nonlocal initialized
        engine, queue, archive = await setup(tmp_path)
        try:
            async with engine.begin() as conn:
                await conn.run_sync(strategy_metadata.create_all)
            api.state.market_archive = archive
            api.state.archive_downloads = SimpleNamespace(store=queue)
            api.state.replays = SessionRegistry()
            api.state.strategy_service = StrategyService(StrategyStore(engine),
                lambda body: prepare_strategy_run(api, body))
            api.state.strategy_service.start()
            if not initialized:
                for exchange in ("moex", "bybit"):
                    body = request(exchange, count=1)
                    key = DayKey(day=body.start_day, instrument=body.instrument)
                    await archive.publish(key, [candle(key, i, 100+i%30) for i in range(120)], source="fixture")
                initialized = True
            yield
        finally:
            await api.state.strategy_service.stop()
            await api.state.replays.close_all()
            await engine.dispose()

    api = FastAPI(lifespan=lifespan)
    # Copy only registered routes: do not run the real service lifespan.
    api.router.routes.extend(app.router.routes)
    def forbidden(*args, **kwargs):
        raise AssertionError("Unexpected provider creation")
    receipt = tmp_path/"receipt.json"
    with patch("app.main.bybit_client", forbidden), patch("app.main.moex_client_for_app", forbidden):
        with TestClient(api) as client:
            prepare(client, ("moex","bybit"), date(2025,12,1), 60, receipt, True)
        # New service/DB engine and archive store, without republishing data.
        with TestClient(api) as client:
            verify(client, receipt)
