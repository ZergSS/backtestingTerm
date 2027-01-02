"""Portable acceptance harness regression; actual Docker isolation is a separate gate."""
import asyncio
from datetime import date, timedelta
from time import sleep
from unittest.mock import patch

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy.ext.asyncio import create_async_engine

from app.backtest.data import BacktestInput, HistoricalDataset, StrategySpec
from app.models.market import Candle
from app.strategies.http import router
from app.strategies.isolated.worker import load_strategy
from app.strategies.release_acceptance import SOURCE, checkpoint, plan, prepare, verify
from app.strategies.sdk import run_strategy
from app.strategies.service import StrategyService
from app.strategies.store import StrategyStore, metadata
from app.strategies.acceptance import scenario


def test_extended_plan_and_checkpoint_pages():
    payload = scenario("bybit", date(2025, 12, 1), {"id": "a"*32, "revision": 1})
    body = plan(payload, 130, 2, 60)
    assert body["spec"]["max_trials"] == 130
    assert body["spec"]["research_budget"]["bar_evaluations"] == 2880*130
    rows = [{"index": n} for n in reversed(range(130))]
    calls = []

    def handler(req):
        start, limit = int(req.url.params["offset"]), int(req.url.params["limit"])
        calls.append((start, limit))
        return httpx.Response(200, json=rows[start:start+limit])

    with httpx.Client(base_url="http://test", transport=httpx.MockTransport(handler)) as client:
        assert checkpoint(client, "/api/optimizations/test", 130) == list(reversed(rows))
        assert calls == [(0, 100), (100, 30), (130, 1)]
        rows[1] = rows[0]
        with pytest.raises(RuntimeError, match="Duplicate checkpoint"):
            checkpoint(client, "/api/optimizations/test", 130)


def test_release_prepare_and_verify_after_restart(tmp_path, monkeypatch):
    monkeypatch.setenv("STRATEGY_MAX_PARALLEL", "2")
    receipt = tmp_path/"receipt.json"
    db = "sqlite+aiosqlite:///" + str(tmp_path/"release.db")
    calls = []

    async def frozen(body):
        calls.append(body.instrument.symbol)
        # 240 minutes suffice for the latest possible 15m signal entry/exit.
        candles = []
        for i in range(240):
            p = 300 + i % 19
            start = body.start + timedelta(minutes=i)
            candles.append(Candle(open_time=start, close_time=start+timedelta(minutes=1),
                                  open=p, high=p+1, low=p-1, close=p, volume=10))
        data = HistoricalDataset.from_history(instrument=body.instrument, warmup_start=body.warmup_start,
                                              start=body.start, end=body.end, candles=candles)
        return BacktestInput.from_config(data, body.config)

    def trusted_test_runner(inputs, source, **kwargs):
        # Only the constant release fixture, never arbitrary user code.
        assert source == SOURCE
        sleep(.025)  # Make a mid-run pause observable without touching production timeouts.
        return run_strategy(inputs, lambda env: load_strategy(SOURCE, env, kwargs["parameters"]),
                            signal_timeframe=kwargs["signal_timeframe"], cancelled=kwargs["cancelled"],
                            strategy_spec=StrategySpec.from_parameters("isolated-python", "1",
                                {"image_id": "sha256:"+"a"*64, "parameters": kwargs["parameters"]}))

    async def exercise():
        engine = create_async_engine(db)
        async with engine.begin() as conn:
            await conn.run_sync(metadata.create_all)
        service = StrategyService(StrategyStore(engine), frozen, broker_socket="/fake")
        service.python_available = lambda: True
        app = FastAPI()
        app.state.strategy_service = service
        app.include_router(router)
        # The same sync CLI calls real ASGI endpoints through a test transport.
        loop = asyncio.get_running_loop()
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as api:
            def bridge(req):
                future = asyncio.run_coroutine_threadsafe(
                    api.request(req.method, req.url, headers=req.headers, content=req.content), loop)
                response = future.result(timeout=90)
                return httpx.Response(response.status_code, content=response.content, headers=response.headers)

            def run_cli(fun, *args):
                with httpx.Client(base_url="http://test", transport=httpx.MockTransport(bridge)) as client:
                    return fun(client, *args)

            try:
                with patch("app.strategies.python_optimization.run_isolated", side_effect=trusted_test_runner), patch(
                        "app.strategies.service.run_isolated", side_effect=trusted_test_runner):
                    service.start()
                    await asyncio.to_thread(run_cli, prepare, ("bybit",), date(2025,12,1),
                                            40, 2, 60, receipt, {})
                    assert len(calls) == 2
                    await service.stop()
                    await engine.dispose()
                    engine = create_async_engine(db)
                    async def no_provider(_):
                        raise AssertionError("Resume and exact candidate must use frozen input")
                    service = StrategyService(StrategyStore(engine), no_provider, broker_socket="/fake")
                    service.python_available = lambda: True
                    app.state.strategy_service = service
                    service.start()
                    await asyncio.to_thread(run_cli, verify, receipt, 60)
                    assert len(calls) == 2
            finally:
                await service.stop()
                await engine.dispose()
    asyncio.run(exercise())
