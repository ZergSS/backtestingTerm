"""Equity recording must not serialize the account or scan closed trades."""
from datetime import UTC, datetime, timedelta
from decimal import Decimal as D
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

from app.models.market import Candle, Exchange, Timeframe
from app.replay.clock import VirtualClock
from app.replay.engine import ReplayEngine
from app.spot import SpotEngine
from app.inverse import InverseEngine
from app.moex_futures import MoexFuturesEngine
from app.trading import AccountConfig, OrderRequest, TradingEngine

START = datetime(2024, 1, 1, tzinfo=UTC)
MINUTE = timedelta(minutes=1)


def bar(i, price):
    return Candle(open_time=START+i*MINUTE, close_time=START+(i+1)*MINUTE,
                  open=price, high=price, low=price, close=price, volume=10)


class EquityFastTests(TestCase):
    def test_equity_matches_snapshot_during_trade_lifecycle(self):
        for model, extra, size, leverage, sides in [
            (TradingEngine, {}, "100", 3, ("long", "short")),
            (TradingEngine, {"margin_mode": "cross"}, "100", 3, ("long", "short")),
            (TradingEngine, {"max_leverage": D(5), "quantity_step": D(1)}, "100", 2, ("long", "short")),
            (SpotEngine, {}, "100", 1, ("long",)),
            (InverseEngine, {"quantity_step": D(1)}, "1", 2, ("long", "short")),
            (MoexFuturesEngine, {"contract_margin": D(50), "tick_value": D(2),
                                 "price_step": D(1), "quantity_step": D(1)}, "2", 1, ("long", "short")),
        ]:
            for side in sides:
                with self.subTest(model=model.__name__, extra=extra, side=side):
                    a = model(AccountConfig(**extra), START, D(100))
                    def check():
                        self.assertEqual(a.equity(), a.snapshot()["equity"])
                    check()
                    order = a.submit(OrderRequest(side=side, margin=D(size), leverage=leverage), START)
                    check()
                    a.on_candle(bar(0, 100))
                    self.assertEqual(order.status, "filled")
                    check()
                    a.on_candle(bar(1, 110))
                    check()
                    a.request_close(START+2*MINUTE, order.id, D(".5"))
                    a.on_candle(bar(2, 105))
                    check()
                    if order.id in a.positions:
                        a.request_close(START+3*MINUTE, order.id)
                        a.on_candle(bar(3, 100))
                    self.assertFalse(a.positions)
                    check()

    def test_historical_mark_and_funding_are_used(self):
        a = TradingEngine(AccountConfig(historical_risk=True), START, D(100))
        a.risk_marks[START+MINUTE] = (D(100),)*4
        a.submit(OrderRequest(side="long", margin=D(100)), START)
        a.on_candle(bar(0, 100))
        a.mark_price = D(90)
        a.positions[next(iter(a.positions))].funding_paid = D(2)
        self.assertEqual(a.equity(), a.snapshot()["equity"])
        self.assertEqual(a.equity(), a.cash + D(88))

    def test_replay_equity_does_not_call_snapshot(self):
        class NoScan(list):
            def __iter__(self):
                raise AssertionError("Equity must not scan closed trades")

        for market in ("linear", "spot", "inverse", "shares", "futures"):
            with self.subTest(market=market):
                replay = ReplayEngine(VirtualClock(START, START+3*MINUTE),
                                      Exchange.MOEX if market in ("shares", "futures") else Exchange.BYBIT,
                                      Timeframe.M1, [bar(i, 100) for i in range(3)])
                replay.stream_spec = SimpleNamespace(market=market)
                extra = {"contract_margin": D(50), "tick_value": D(2), "price_step": D(1)} if market == "futures" else {}
                replay.initialize_trading(AccountConfig(**extra))
                a = replay.trading
                expected = a.snapshot()["equity"]
                a.trades = NoScan()
                with patch.object(a, "snapshot", side_effect=AssertionError("Full snapshot called")):
                    replay.seek(START+3*MINUTE)
                self.assertEqual(len(replay.equity_history), 4)
                for point in replay.equity_history:
                    self.assertEqual(point.equity, expected)
                    self.assertEqual(point.balance, a.cash)
