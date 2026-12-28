"""Public market-data adapters -> fixed history -> offline execution -> reports."""
from datetime import UTC, datetime, timedelta, timezone
from decimal import Decimal as D
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase

import httpx

from app.backtest.data import InstrumentKey, StrategySpec
from app.backtest.preparation import prepare_backtest_input
from app.backtest.reporting import build_report
from app.backtest.runner import Close, Strategy, Submit, run_backtest
from app.cache.candles import CandleCache
from app.market_data.loader import HistoryLoader
from app.models.market import Candle, Exchange, Timeframe
from app.providers.base import ProviderError
from app.providers.bybit import BybitProvider
from app.providers.moex import MoexProvider
from app.replay.clock import VirtualClock
from app.replay.engine import ReplayEngine
from app.trading import AccountConfig, OrderRequest

START = datetime(2024, 1, 8, 7, tzinfo=UTC)
MIN = timedelta(minutes=1)
MSK = timezone(timedelta(hours=3))


def timestamp(i):
    return int((START+i*MIN).timestamp()*1000)


def candle(i, price=100, step=MIN):
    return Candle(open_time=START+i*step, close_time=START+(i+1)*step, open=price,
                  high=price, low=price, close=price, volume=1)


class RoundTrip(Strategy):
    def __init__(self, request, close_index):
        self.request = request
        self.close_index = close_index

    def on_bar(self, c):
        if c.index == 0:
            return [Submit(request=self.request)]
        if c.index == self.close_index:
            return [Close(position_id=c.positions[0].id)]


def replay_result(prepared, request, close_index):
    d = prepared.dataset
    r = ReplayEngine(VirtualClock(d.start, d.end), d.instrument.exchange,
                     d.instrument.base_timeframe, d.candles, d.instrument.base_seconds)
    r.stream_spec = SimpleNamespace(market=d.instrument.market)
    r.initialize_trading(prepared.account_config())
    if r.trading.config.historical_risk:
        r.trading.risk_marks, r.trading.risk_funding = d.risk_inputs()
    for i, row in enumerate(d.trading_candles()):
        r.seek(row.close_time)
        if i == 0:
            order = r.trading.submit(request, row.close_time)
        if i == close_index:
            r.trading.request_close(row.close_time, order.id)
    return r


class BacktestIntegrationTests(IsolatedAsyncioTestCase):
    async def test_bybit_http_to_frozen_risk_execution_and_report(self):
        calls = []
        prices = {0:100, 1:100, 2:100, 4:105, 5:110}
        def handler(req):
            path, params = req.url.path, req.url.params
            calls.append(path)
            if path.endswith("/kline"):
                rows = [[str(timestamp(i)), str(p), str(p), str(p), str(p), "10", "100"]
                        for i, p in reversed(list(prices.items()))]
                start, end = int(params["start"]), int(params["end"])
                rows = [r for r in rows if start <= int(r[0]) <= end]
            elif path.endswith("/mark-price-kline"):
                start, end = int(params["start"]), int(params["end"])
                rows = [[str(timestamp(i)), "100", "100", "100", "100"]
                        for i in reversed(range(1,6)) if start <= timestamp(i) <= end]
            elif path.endswith("/funding/history"):
                start, end = int(params["startTime"]), int(params["endTime"])
                rows = [{"fundingRateTimestamp": str(timestamp(5)), "fundingRate": ".001"}] if (
                    start < timestamp(5) <= end) else []
            else:
                raise AssertionError(path)
            return httpx.Response(200, json={"retCode":0, "result":{"list":rows}})

        async with httpx.AsyncClient(base_url="https://api.bybit.com",
                                     transport=httpx.MockTransport(handler)) as client:
            frozen = await prepare_backtest_input(
                HistoryLoader(CandleCache()), BybitProvider(client),
                instrument=InstrumentKey(exchange="bybit", market="linear", symbol="BTCUSDT"),
                warmup_start=START, start=START+MIN, end=START+6*MIN,
                config=AccountConfig(fee_rate=D(".001"), historical_risk=True))
        self.assertIn("/v5/market/kline", calls)
        self.assertIn("/v5/market/mark-price-kline", calls)
        self.assertIn("/v5/market/funding/history", calls)
        self.assertEqual(len(frozen.dataset.candles), 5)
        self.assertEqual(len(frozen.dataset.marks), 5)
        before = len(calls)
        request = OrderRequest(side="long", margin=D(100), leverage=2)
        spec = StrategySpec.from_parameters("integration", "1", {"side":"long"})
        first = run_backtest(frozen, lambda: RoundTrip(request, 2), strategy_spec=spec)
        second = run_backtest(frozen, lambda: RoundTrip(request, 2), strategy_spec=spec)
        self.assertEqual(first, second)
        self.assertEqual(len(calls), before)  # closed client, no API access in runner/report
        self.assertEqual(first.trades[0]["funding_paid"], D(".2"))
        self.assertEqual(first.trades[0]["exit"], D(110))
        self.assertEqual(first.processed_bars, 4)
        manual = replay_result(frozen, request, 2)
        self.assertEqual(first.equity_history, tuple(manual.equity_history))
        a, b = build_report(first), build_report(second)
        self.assertEqual(a.to_json(), b.to_json())
        self.assertEqual(a.csv("trades"), b.csv("trades"))
        self.assertEqual(a.metadata["input_id"], frozen.input_id)

    async def test_moex_paginated_http_gaps_and_market_models(self):
        # Both MOEX market models use the same normalized candle path.
        for market, symbol, config, amount in (
            ("shares","SBER",AccountConfig(balance=D(10000), quantity_step=D(10),
                                         min_quantity=D(10), max_leverage=D(5)),2000),
            ("futures","RIH4",AccountConfig(balance=D(10000), contract_margin=D(1000),
                                            tick_value=D(2), price_step=D(1),
                                            quantity_step=D(1), min_quantity=D(1)),2),
        ):
            with self.subTest(market=market):
                calls = []
                columns = ["begin","end","open","high","low","close","volume"]
                rows = []
                for i,p in [(0,100),(1,100),(3,105),(4,110)]:
                    a = (START+i*MIN).astimezone(MSK)
                    b = a+MIN-timedelta(seconds=1)
                    rows.append([a.strftime("%Y-%m-%d %H:%M:%S"),
                                 b.strftime("%Y-%m-%d %H:%M:%S"),p,p,p,p,10])
                def handler(req):
                    calls.append(req.url.path)
                    offset = int(req.url.params["start"])
                    return httpx.Response(200, json={"candles":{"columns":columns,
                                                               "data":rows[offset:offset+2]}})
                async with httpx.AsyncClient(base_url="https://iss.moex.com",
                                             transport=httpx.MockTransport(handler)) as client:
                    loader = HistoryLoader(CandleCache())
                    args = dict(instrument=InstrumentKey(exchange="moex", market=market, symbol=symbol),
                                warmup_start=START,start=START+MIN,end=START+5*MIN,config=config)
                    frozen = await prepare_backtest_input(loader, MoexProvider(client), **args)
                    count = len(calls)
                    cached = await prepare_backtest_input(loader, MoexProvider(client), **args)
                    self.assertEqual(count, len(calls))
                    self.assertEqual(frozen.input_id, cached.input_id)
                self.assertEqual(len(frozen.dataset.candles), 4)
                self.assertEqual(frozen.dataset.candles[2].open_time, START+3*MIN)
                for side in ("long","short"):
                    request = OrderRequest(side=side, margin=D(amount))
                    run = run_backtest(frozen, lambda: RoundTrip(request,1))
                    manual = replay_result(frozen, request,1)
                    self.assertEqual(run.equity_history, tuple(manual.equity_history))
                    self.assertEqual(run.trades[0]["entry"], D(105))
                    self.assertEqual(run.trades[0]["exit"], D(110))
                    self.assertEqual(build_report(run).metadata["currency"], "RUB")

    async def test_invalid_period_and_market_config_rejected_before_fetch(self):
        class NeverProvider:
            async def get_candles(self,*args):
                raise AssertionError("Invalid input must not call provider")
        loader = HistoryLoader(CandleCache())
        p = NeverProvider()
        key = InstrumentKey(exchange="bybit", market="linear", symbol="BTCUSDT")
        args = dict(instrument=key,warmup_start=START,start=START,end=START+MIN,
                    config=AccountConfig())
        for patch in (dict(end=datetime(2100,1,1,tzinfo=UTC)),
                      dict(start=START+timedelta(seconds=30)),
                      dict(warmup_start=START.replace(tzinfo=None)),
                      dict(instrument=InstrumentKey(exchange="bybit",market="spot",symbol="BTCUSDT"),
                           config=AccountConfig(margin_mode="cross")),
                      dict(config=AccountConfig(historical_risk=True))):
            with self.subTest(patch=patch), self.assertRaises(ValueError):
                await prepare_backtest_input(loader,p,**{**args,**patch})

    async def test_no_trade_history_and_provider_failure_do_not_make_input(self):
        class Provider:
            def __init__(self, fail):
                self.fail=fail
            async def get_candles(self,*args):
                if self.fail:
                    raise ProviderError("unavailable")
                return []
        for fail, error in ((False, ValueError), (True, ProviderError)):
            with self.subTest(fail=fail), self.assertRaises(error):
                await prepare_backtest_input(HistoryLoader(CandleCache()), Provider(fail),
                    instrument=InstrumentKey(exchange="bybit",market="spot",symbol="BTCUSDT"),
                    warmup_start=START,start=START,end=START+MIN,config=AccountConfig())

    async def test_missing_historical_mark_rejected(self):
        class Provider:
            async def get_candles(self,*args):
                return [candle(0),candle(1)]
            async def _get(self,path,params):
                return {"list": []}
        with self.assertRaisesRegex(ProviderError,"Missing historical Mark Price"):
            await prepare_backtest_input(HistoryLoader(CandleCache()), Provider(),
                instrument=InstrumentKey(exchange="bybit",market="linear",symbol="BTCUSDT"),
                warmup_start=START,start=START,end=START+2*MIN,
                config=AccountConfig(historical_risk=True))

    async def test_config_snapshot_before_loading_and_30_second_input(self):
        config = AccountConfig(balance=D(1000))
        class Provider:
            async def get_candles(self,market,symbol,timeframe,start,end):
                self.timeframe=timeframe
                config.balance=D(2000)
                return [candle(i,step=MIN/2) for i in range(4)]
        provider=Provider()
        frozen=await prepare_backtest_input(HistoryLoader(CandleCache()), provider,
            instrument=InstrumentKey(exchange="bybit",market="linear",symbol="BTCUSDT",
                                     base_timeframe="30s"),
            warmup_start=START,start=START+MIN/2,end=START+2*MIN,config=config)
        self.assertEqual(provider.timeframe,Timeframe.S30)
        self.assertEqual(frozen.account_config().balance,D(1000))
        self.assertEqual(config.balance,D(2000))
        run=run_backtest(frozen,Strategy)
        self.assertEqual(run.processed_bars,3)
        self.assertEqual(run.final_state["equity"],D(1000))
