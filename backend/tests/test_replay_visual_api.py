"""11.2 API acceptance using saved revisions and an offline historical tape."""
import asyncio
from datetime import timedelta
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase

import httpx
from fastapi import FastAPI
from sqlalchemy.ext.asyncio import create_async_engine

from app.backtest.data import BacktestInput, HistoricalDataset
from app.main import app
from app.models.market import Exchange, Timeframe
from app.replay.clock import VirtualClock
from app.replay.engine import ReplayEngine
from app.replay.sessions import CreateReplay, SessionRegistry
from app.strategies.models import PythonDraft
from app.strategies.store import StrategyStore, metadata
from app.strategies.visual import run_visual
from app.trading import AccountConfig
from test_backtest_runner import START, MIN, bar
from test_replay_strategy_execution import assert_parity
from test_strategy_service import visual


class ReplayVisualAPI(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.db = create_async_engine("sqlite+aiosqlite://")
        async with self.db.begin() as conn:
            await conn.run_sync(metadata.create_all)
        self.store = StrategyStore(self.db)
        # Reuse actual HTTP routes but no exchange clients or background jobs.
        api = FastAPI()
        api.include_router(app.router)
        api.state.replays = SessionRegistry()
        api.state.strategy_service = SimpleNamespace(store=self.store)
        self.api = api
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=api), base_url="http://test")
        self.addAsyncCleanup(self.db.dispose)
        self.addAsyncCleanup(self.client.aclose)
        self.addAsyncCleanup(api.state.replays.close_all)
        self.draft = visual("Original revision")
        self.key = (await self.store.create(self.draft))["id"]

    def session(self, exchange="bybit", market="linear", symbol="BTCUSDT", frame=Timeframe.M1):
        self.rows = [bar(i, p) for i, p in enumerate([99, 101, 103, 98, 97, 96, 95])]
        start, end = START + MIN, START + 7 * MIN
        self.engine = ReplayEngine(VirtualClock(start, end, source=lambda: 0),
                                   Exchange(exchange), frame, self.rows)
        self.engine.stream_spec = CreateReplay(exchange=exchange, market=market, symbol=symbol,
                                               timeframe=frame, start=start, end=end)
        self.engine.warmup_start = start - timedelta(days=2)
        self.engine.stream_lock = asyncio.Lock()
        key = self.api.state.replays.add(self.engine)
        self.url = "/api/replay/" + key
        self.body = {"strategy_id": self.key, "revision": 1, "warmup_days": 1,
                     "config": {"balance": "1000", "fee_rate": "0"}}

    async def attach(self, **changes):
        return await self.client.post(self.url + "/strategy", json={**self.body, **changes})

    async def command(self, action, **kwargs):
        response = await self.client.post(self.url + "/command", json={"action": action, **kwargs})
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    async def test_saved_revision_http_parity_and_retry(self):
        for exchange, market, symbol in [("bybit", "linear", "BTCUSDT"), ("moex", "shares", "SBER")]:
            with self.subTest(exchange=exchange):
                self.session(exchange, market, symbol)
                # Select v1 even when latest saved revision is different.
                if exchange == "bybit":
                    await self.store.revise(self.key, 1, visual("Changed revision"))
                attached = await self.attach()
                self.assertEqual(attached.status_code, 200, attached.text)
                state = attached.json()["state"]
                info = state["strategy_attachment"]
                self.assertEqual(info["name"], "Original revision")
                self.assertEqual(info["revision"], 1)
                self.assertEqual(info["warmup_bars"], 1)
                self.assertEqual(state["strategy_processed_bars"], 0)
                self.assertFalse(self.engine.trading.orders)
                self.assertEqual((await self.client.get(self.url)).json()["state"]["strategy_attachment"], info)
                account = self.engine.trading
                await self.command("step")
                self.assertEqual(account.orders[0].status, "pending")
                # Retries do not replace the account or consume candles again.
                retry = await self.attach()
                self.assertEqual(retry.status_code, 200)
                self.assertIs(account, self.engine.trading)
                self.assertEqual(retry.json()["state"]["strategy_processed_bars"], 1)
                self.assertEqual((await self.attach(revision=2)).status_code, 409)
                self.assertEqual((await self.attach(config={"balance": "2000"})).status_code, 409)
                manual = await self.client.post(self.url + "/trading/orders",
                                                json={"side": "long", "margin": "10"})
                self.assertEqual(manual.status_code, 409)
                # Chart timeframe is independent from signal timeframe.
                self.engine.install_chart_context(Timeframe.M5, ())
                changed = await self.command("timeframe", timeframe="5m")
                self.assertEqual(changed["strategy_attachment"]["signal_timeframe"], "1m")
                self.assertEqual(changed["strategy_processed_bars"], 1)
                await self.command("seek", position=self.engine.clock.end.isoformat())
                dataset = HistoricalDataset.from_history(
                    instrument=self.engine.strategy_execution.instrument,
                    warmup_start=self.engine.clock.start - timedelta(days=1),
                    start=self.engine.clock.start, end=self.engine.clock.end, candles=self.rows)
                expected = run_visual(BacktestInput.from_config(dataset,
                                      AccountConfig.model_validate(self.body["config"])), self.draft.definition)
                assert_parity(expected, self.engine)
                self.assertGreater(len(expected.trades), 0)
                self.assertEqual((await self.client.get(self.url + "/trading/statistics")).status_code, 200)
                self.assertEqual((await self.client.delete(self.url + "/trading/account")).status_code, 200)
                cleared = (await self.client.get(self.url)).json()["state"]
                self.assertFalse(cleared["strategy_active"])
                self.assertIsNone(cleared["strategy_attachment"])
                self.assertEqual((await self.attach()).status_code, 409)
                await self.command("stop")
                self.assertEqual((await self.attach()).status_code, 200)
                await self.client.delete(self.url)

    async def test_invalid_revision_archived_python_and_risk(self):
        self.session()
        self.assertEqual((await self.attach(revision=99)).status_code, 404)
        self.assertEqual((await self.attach(strategy_id="0"*32)).status_code, 404)
        await self.store.archive(self.key)
        self.assertEqual((await self.attach()).status_code, 409)
        await self.store.restore(self.key)
        py = await self.store.create(PythonDraft(kind="python", name="Not executed",
                                                source="raise RuntimeError('must never execute')"))
        self.assertEqual((await self.attach(strategy_id=py["id"])).status_code, 503)
        self.assertEqual((await self.attach(config={"historical_risk": True})).status_code, 422)
        self.assertEqual((await self.attach(warmup_days=3)).status_code, 422)
        self.assertIsNone(self.engine.trading)
        self.assertIsNone(self.engine.strategy_attachment)
        self.assertEqual((await self.attach()).status_code, 200)
        # Archived/deleted source cannot change an already attached revision.
        await self.store.archive(self.key)
        await self.store.purge(self.key)
        self.assertEqual((await self.attach()).status_code, 200)
        await self.command("step")
        self.assertEqual(self.engine.strategy_execution.processed_bars, 1)

    async def test_market_constraints_match_offline_backtest(self):
        self.session("bybit", "spot", "BTCUSDT")
        short = self.draft.definition.model_copy(update={"short_entry": self.draft.definition.long_entry})
        saved = await self.store.create(self.draft.model_copy(update={"definition": short}))
        self.assertEqual((await self.attach(strategy_id=saved["id"])).status_code, 422)
        leverage = self.draft.definition.risk.model_copy(update={"leverage": 2})
        leveraged = self.draft.definition.model_copy(update={"risk": leverage})
        saved = await self.store.create(self.draft.model_copy(update={"definition": leveraged}))
        self.assertEqual((await self.attach(strategy_id=saved["id"])).status_code, 422)
        self.assertIsNone(self.engine.trading)
        self.session("bybit", "linear", "BTCUSDT")
        self.assertEqual((await self.attach(strategy_id=saved["id"],
                                          config={"max_leverage": "1"})).status_code, 422)
        self.assertIsNone(self.engine.trading)

    async def test_concurrent_attach_and_manual_account_guard(self):
        self.session()
        self.engine.initialize_trading(AccountConfig())
        self.assertEqual((await self.attach()).status_code, 409)
        self.engine.reset_trading()
        a, b = await asyncio.gather(self.attach(), self.attach())
        self.assertEqual((a.status_code, b.status_code), (200, 200))
        self.assertEqual(a.json()["state"]["strategy_attachment"], b.json()["state"]["strategy_attachment"])
        self.assertEqual(len(self.engine.equity_history), 1)
        self.assertEqual(self.engine.strategy_execution.processed_bars, 0)

    async def test_sdk_persistent_remote_and_cleanup(self):
        from pathlib import Path
        from time import monotonic
        from unittest.mock import patch
        from test_strategy_broker import FakeFactory, IMAGE
        from app.strategies.isolated.protocol import SandboxError
        self.session()
        saved = await self.store.create(PythonDraft(kind="python", name="SDK",
            source="raise RuntimeError('must never execute in API')", signal_timeframe="1m"))
        self.body["strategy_id"] = saved["id"]
        factory = FakeFactory()
        channels = []
        class Transport:
            def __init__(self, path, *, cancelled, total_seconds, profile_image):
                self.deadline = monotonic()+total_seconds
                self.image_id = IMAGE
                self.inner = factory(IMAGE, cancelled=cancelled, total_seconds=total_seconds)
                self.closed = False
                channels.append(self)
            def __enter__(self):
                self.inner.__enter__()
                return self
            def exchange(self, raw, timeout):
                return self.inner.exchange(raw, timeout)
            def ping(self):
                pass
            def __exit__(self, *exc):
                if not self.closed:
                    self.closed = True
                    self.inner.__exit__(*exc)
            def abort(self):
                self.__exit__(None,None,None)
        with patch("app.main.replay_python_available", return_value=True), \
             patch("app.main.replay_socket", return_value=Path("/fake/replay.sock")), \
             patch("app.replay.python_runtime.BrokerSandbox", Transport):
            attached = await self.attach()
            self.assertEqual(attached.status_code, 200, attached.text)
            info = attached.json()["state"]["strategy_attachment"]
            self.assertEqual((info["kind"], info["image_id"], info["warmup_bars"]), ("python", IMAGE, 1))
            self.assertEqual([m["kind"] for m in factory.frames], ["init","warmup"])
            await self.command("step")
            self.engine.install_chart_context(Timeframe.M5, ())
            await self.command("timeframe", timeframe="5m")
            self.assertEqual((await self.attach()).status_code, 200)
            self.assertEqual(len(channels), 1)
            await self.command("seek", position=self.engine.clock.end.isoformat())
            self.assertTrue(channels[0].closed)
            self.assertIsNone(self.engine.remote_runtime)
            self.assertEqual([m["kind"] for m in factory.frames], ["init","warmup"]+["signal"]*6)
            self.assertEqual(self.engine.strategy_execution.processed_bars, 6)
            self.assertGreater(len(self.engine.trading.trades),0)
            from app.strategies.isolated.host import RemoteStrategy
            from app.strategies.sdk import run_strategy
            dataset = HistoricalDataset.from_history(
                instrument=self.engine.strategy_execution.instrument,
                warmup_start=self.engine.clock.start-timedelta(days=1),
                start=self.engine.clock.start, end=self.engine.clock.end, candles=self.rows)
            with Transport(None, cancelled=lambda:False, total_seconds=10, profile_image=None) as offline:
                expected = run_strategy(BacktestInput.from_config(dataset, AccountConfig.model_validate(self.body["config"])),
                    lambda env: RemoteStrategy(env, offline, "pass", {}), signal_timeframe=Timeframe.M1)
            assert_parity(expected, self.engine)
            channels.pop()
            self.assertEqual((await self.client.delete(self.url+"/trading/account")).status_code,200)
            await self.command("stop")
            self.assertEqual((await self.attach()).status_code,200)
            self.assertEqual(len(channels),2)
            with patch.object(channels[1], "exchange", side_effect=SandboxError("test failure")):
                failed = await self.command("step")
            self.assertIsNotNone(failed["strategy_error"])
            self.assertTrue(channels[1].closed)
            self.assertEqual((await self.client.post(self.url+"/command",json={"action":"play"})).status_code,422)
            await self.client.delete(self.url)
