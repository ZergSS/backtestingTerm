"""Frozen OHLCV selections and offline Replay/Backtest/optimization integration."""
import asyncio
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import patch

import httpx
import pytest
from fastapi import FastAPI
from test_archive_downloads import START, request, setup
from test_archive_quality import candle
from test_strategy_service import await_status, visual

from app.cache.candles import CandleCache
from app.main import app, extend_replay, prepare_strategy_run
from app.market_data.archive import DayKey
from app.market_data.archive_inventory import InventoryService
from app.market_data.archive_jobs import JobConflict
from app.market_data.archive_quality import CalendarBatch, CalendarDay, CalendarStore
from app.market_data.datasets import DatasetReader, DatasetStore
from app.market_data.loader import HistoryLoader
from app.models.market import Timeframe
from app.providers.base import ProviderError
from app.replay.sessions import SessionRegistry
from app.strategies.models import RunRequest
from app.strategies.optimization import OptimizationSpec, ParameterAxis, optimize_visual
from app.strategies.service import StrategyService
from app.strategies.store import StrategyStore
from app.strategies.store import metadata as strategy_metadata
from app.strategies.visual import run_visual


@pytest.mark.parametrize("exchange", ["moex", "bybit"])
def test_hybrid_archive_precedes_cache_and_fetches_only_missing_day(tmp_path, exchange):
    async def run():
        engine, _store, archive = await setup(tmp_path)
        try:
            body = request(exchange, count=2)
            a = DayKey(day=START, instrument=body.instrument)
            b = DayKey(day=START+timedelta(days=1), instrument=body.instrument)
            published = await archive.publish(a, [candle(a)], source="fixture")
            calls = []
            class Provider:
                async def get_candles(self, market, symbol, timeframe, begin, end):
                    calls.append((begin, end))
                    assert begin == b.start and end == b.end
                    return [candle(b)]
            loader = HistoryLoader(CandleCache(), archive=archive)
            args = (Provider(), body.instrument.exchange, body.instrument.market,
                    body.instrument.symbol, Timeframe.M1, a.start, b.end)
            assert len(await loader.load(*args)) == 2
            assert calls == [(b.start, b.end)]
            assert len(await loader.load(*args)) == 2 and len(calls) == 1
            newer = await archive.publish(a, [candle(a, price=102)], source="fixture")
            assert (await loader.load(*args))[0].close == 102
            loader.clear()
            assert archive.path(published.id).exists()
            archive.path(newer.id).write_bytes(b"corrupt")
            with pytest.raises(ProviderError, match="Archive error"):
                await loader.load(*args)
            assert len(calls) == 1
        finally:
            await engine.dispose()
    asyncio.run(run())


@pytest.mark.parametrize("exchange", ["moex", "bybit"])
def test_frozen_dataset_offline_and_integration(tmp_path, exchange):
    async def run():
        engine, store, archive = await setup(tmp_path)
        api = FastAPI()
        api.include_router(app.router)
        api.state.market_archive = archive
        api.state.archive_downloads = SimpleNamespace(store=store)
        api.state.replays = SessionRegistry()
        try:
            async with engine.begin() as conn:
                await conn.run_sync(strategy_metadata.create_all)
            api.state.strategy_service = StrategyService(StrategyStore(engine), lambda body: prepare_strategy_run(api, body))
            body = request(exchange, count=3)
            a = DayKey(day=START, instrument=body.instrument)
            b = DayKey(day=START+timedelta(days=1), instrument=body.instrument)
            c = DayKey(day=START+timedelta(days=2), instrument=body.instrument)
            first = await archive.publish(a, [candle(a, i, p) for i,p in enumerate(
                [99,101,103,98,97,96,103,105,95,101])], source="fixture")
            await archive.publish(b, [candle(b, i, 100+i) for i in range(5)], source="fixture")
            sets = DatasetStore(archive, store)
            with pytest.raises(JobConflict, match="Missing archive days"):
                await sets.create(body)
            await CalendarStore(engine).publish(CalendarBatch(entries=(CalendarDay(
                key=c, sessions=(), source="synthetic test closure", confirmed=True),)))
            frozen = await sets.create(body)
            assert (await sets.create(body))["id"] == frozen["id"]
            assert (await sets.list())[0]["closed_days"] == 1
            assert (await sets.list())[0]["partial_days"] == 2
            reader = DatasetReader(archive, frozen)
            assert [r["row_count"] for r in frozen["days"]] == [10,5,0]
            with pytest.raises(JobConflict, match="pinned"):
                await InventoryService(archive, store).remove(first.id)
            await archive.publish(a, [candle(a, i, 200+i) for i in range(10)], source="refresh")
            assert (await sets.create(body))["id"] != frozen["id"]
            ins = body.instrument
            config = {"balance":"100000", "fee_rate":"0"}
            strategy = visual("Frozen scenario")
            saved = await api.state.strategy_service.store.create(strategy)
            run_request = RunRequest(strategy_id=saved["id"], revision=1, instrument=ins,
                warmup_start=a.start, start=a.start+timedelta(minutes=1), end=c.end,
                config=config, archive_dataset_id=frozen["id"])
            def forbidden(*args, **kwargs):
                raise AssertionError("OFFLINE: attempted to construct exchange HTTP client")
            with patch("app.main.bybit_client", forbidden), patch("app.main.moex_client_for_app", forbidden):
                inputs = await prepare_strategy_run(api, run_request)
                assert inputs == await prepare_strategy_run(api, run_request)
                assert inputs.dataset.candles[0].close == 99
                result = run_visual(inputs, strategy.definition)
                assert result == run_visual(inputs, strategy.definition)
                opt = OptimizationSpec(axes=(ParameterAxis(indicator_id="fast", field="period", values=(1,2)),))
                # Use the same frozen preparation path used by the strategy service.
                from benchmarks.strategy_optimization import example
                _, definition = example(1)
                opt_report = optimize_visual(inputs, definition, opt)
                assert opt_report.input_id == inputs.input_id
                assert opt_report == optimize_visual(inputs, definition, opt)
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=api), base_url="http://test") as client:
                    assert (await client.get("/api/market/archive/datasets")).status_code == 200
                    api.state.strategy_service.start()
                    saved_run = await client.post("/api/backtests", json=run_request.model_dump(mode="json"))
                    assert saved_run.status_code == 202, saved_run.text
                    done = await await_status(api.state.strategy_service.store, saved_run.json()["id"])
                    assert done["status"] == "completed", done
                    saved_opt = await client.post("/api/optimizations", json={
                        "run":run_request.model_dump(mode="json"),
                        "spec":{"axes":[{"field":"margin","values":[5,10]}]}})
                    assert saved_opt.status_code == 202, saved_opt.text
                    oid = saved_opt.json()["id"]
                    done_opt = await await_status(api.state.strategy_service.store, oid, kind="optimization")
                    assert done_opt["status"] == "completed", done_opt
                    persisted = (await client.get("/api/optimizations/"+oid+"/report")).json()
                    assert persisted["input_id"] == inputs.input_id
                    await api.state.strategy_service.stop()
                    response = await client.get(f"/api/market/{exchange}/candles", params={
                        "market":ins.market, "symbol":ins.symbol, "timeframe":"5m",
                        "start":a.start.isoformat(), "end":b.end.isoformat(), "archive_dataset_id":frozen["id"]})
                    assert response.status_code == 200, response.text
                    assert response.json()[0]["open"] == 99
                    assert (await client.get(f"/api/market/{exchange}/candles", params={
                        "market":ins.market, "symbol":ins.symbol, "timeframe":"1m",
                        "start":a.start.isoformat(), "end":(c.end+timedelta(minutes=1)).isoformat(),
                        "archive_dataset_id":frozen["id"]})).status_code == 422
                    response = await client.post("/api/replay", json={
                        "exchange":exchange, "market":ins.market, "symbol":ins.symbol,
                        "timeframe":"1m", "start":run_request.start.isoformat(),
                        "end":c.end.isoformat(), "archive_dataset_id":frozen["id"]})
                    assert response.status_code == 200, response.text
                    path = "/api/replay/"+response.json()["id"]
                    replay = api.state.replays.get(response.json()["id"])
                    assert replay.buffered_until == run_request.start+timedelta(days=1)
                    assert (await client.post(path+"/command", json={"action":"timeframe","timeframe":"5m"})).status_code == 200
                    assert (await client.get(path+"/trading/specification")).status_code == 409
                    assert (await client.post(path+"/trading/account", json=config)).status_code == 422
                    manual = await client.post(path+"/trading/account", json={**config, "price_step":"0.01",
                        "quantity_step":"1","min_quantity":"1","min_notional":"0","max_leverage":"1"})
                    assert manual.status_code == 200, manual.text
                    assert (await client.get(path+"/trading/specification")).status_code == 200
                    assert (await client.delete(path+"/trading/account")).status_code == 200
                    attached = await client.post(path+"/strategy", json={
                        "strategy_id":saved["id"], "revision":1, "warmup_days":0, "config":config})
                    assert attached.status_code == 200, attached.text
                    await extend_replay(api, replay)
                    await extend_replay(api, replay)
                    assert replay.buffered_until == c.end and replay.buffer_error is None
                    assert (await client.post(path+"/command", json={"action":"seek","position":c.end.isoformat()})).status_code == 200
                    assert replay.strategy_execution.processed_bars == 14
                    await client.delete(path)
                archive.path(first.id).write_bytes(b"corrupt")
                with pytest.raises(ProviderError, match="Frozen dataset archive error"):
                    await reader.load(None, ins.exchange, ins.market, ins.symbol, Timeframe.M1, a.start, a.end)
        finally:
            if hasattr(api.state, "strategy_service"):
                await api.state.strategy_service.stop()
            await api.state.replays.close_all()
            await engine.dispose()
    asyncio.run(run())
