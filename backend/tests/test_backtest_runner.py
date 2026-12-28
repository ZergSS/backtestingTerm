from datetime import UTC, datetime, timedelta
from decimal import Decimal as D, localcontext
from types import SimpleNamespace
from unittest import TestCase

from app.backtest.data import BacktestInput, HistoricalDataset, InstrumentKey, MarkBar, FundingEvent
from app.backtest.runner import (
    Amend, Cancel, Close, SetBreakeven, SetProtection, SetTrailing, Strategy, Submit, run_backtest,
)
from app.models.market import Candle, Exchange, Timeframe
from app.replay.clock import VirtualClock
from app.replay.engine import ReplayEngine
from app.trading import AccountConfig, OrderRequest

START = datetime(2024, 1, 1, tzinfo=UTC)
MIN = timedelta(minutes=1)


def bar(i, price=100, *, high=None, low=None, close=None, step=MIN):
    return Candle(open_time=START+i*step, close_time=START+(i+1)*step, open=price,
                  high=price if high is None else high, low=price if low is None else low,
                  close=price if close is None else close, volume=10)


def inputs(rows, *, market="linear", symbol="BTCUSDT", exchange="bybit",
           config=None, start=START+MIN, end=None, timeframe="1m", marks=(), funding=()):
    data = HistoricalDataset(
        instrument=InstrumentKey(exchange=exchange, market=market, symbol=symbol,
                                 base_timeframe=timeframe),
        warmup_start=START, start=start, end=end or rows[-1].close_time,
        candles=rows, marks=marks, funding=funding,
    )
    return BacktestInput.from_config(data, config or AccountConfig(fee_rate=D(0)))


def submit(side="long", amount="100", **kwargs):
    return Submit(request=OrderRequest(side=side, margin=D(amount), **kwargs))


class RoundTrip(Strategy):
    def __init__(self, side="long", amount="100", leverage=1):
        self.side = side
        self.amount = amount
        self.leverage = leverage
        self.warmup = []

    def on_warmup(self, candle):
        self.warmup.append(candle)

    def on_bar(self, c):
        if c.index == 0:
            return [submit(self.side, self.amount, leverage=self.leverage)]
        if c.index == 1:
            return [Close(position_id=c.positions[0].id)]


class BacktestRunnerTests(TestCase):
    def test_next_open_gap_warmup_and_repeatability(self):
        rows = [bar(0, 100), bar(1, 100, high=130, low=80, close=110),
                bar(2, 120), bar(5, 130)]
        frozen = inputs(rows, end=START+8*MIN)
        created = []

        def factory():
            s = RoundTrip()
            created.append(s)
            return s

        result = run_backtest(frozen, factory)
        again = run_backtest(frozen, factory)
        self.assertEqual(result, again)
        self.assertEqual(len(created), 2)
        self.assertEqual(created[0].warmup, [rows[0]])
        self.assertEqual(result.warmup_bars, 1)
        self.assertEqual(result.processed_bars, 3)
        self.assertEqual(result.observed_through, rows[-1].close_time)
        self.assertEqual(result.end, START+8*MIN)
        self.assertEqual([p.time for p in result.equity_history],
                         [frozen.dataset.start, *(p.close_time for p in rows[1:])])
        trade, = result.trades
        self.assertEqual(result.orders[0]["created_at"], rows[1].close_time)
        self.assertEqual(trade["entry"], D(120))
        self.assertEqual(trade["exit"], D(130))
        self.assertEqual(trade["opened_at"], rows[2].close_time)
        self.assertEqual(trade["closed_at"], rows[3].close_time)
        self.assertEqual(result.orders[0]["id"], "0"*31+"1")
        self.assertEqual(result.final_state["equity"], D("1008.330"))

    def test_future_changes_do_not_change_prefix(self):
        class Record(Strategy):
            def __init__(self, seen):
                self.seen = seen
            def on_bar(self, c):
                self.seen.append(c)
                if c.index == 0:
                    return [submit()]

        a, b = [], []
        run_backtest(inputs([bar(0), bar(1), bar(2), bar(3, 110)]), lambda: Record(a))
        run_backtest(inputs([bar(0), bar(1), bar(2), bar(3, 500)]), lambda: Record(b))
        self.assertEqual(a[:2], b[:2])
        self.assertFalse(a[0].positions)
        self.assertFalse(a[0].pending_orders)
        self.assertEqual(a[1].positions[0].entry, D(100))
        self.assertNotEqual(a[2].candle, b[2].candle)

    def test_warmup_cannot_trade(self):
        class Invalid(Strategy):
            def on_warmup(self, candle):
                return [submit()]
        with self.assertRaisesRegex(ValueError, "Warmup"):
            run_backtest(inputs([bar(0), bar(1)]), Invalid)

    def test_limit_protection_edit_does_not_retroactively_trigger(self):
        class Protected(Strategy):
            def on_bar(self, c):
                if c.index == 0:
                    return [submit(kind="limit", price=D(95), stop_loss=D(85))]
                if c.index == 1:
                    return [SetProtection(position_id=c.positions[0].id, stop_loss=D(98))]
        result = run_backtest(inputs([bar(0), bar(1), bar(2, 100, low=90),
                                     bar(3, 100, low=97)]), Protected)
        trade, = result.trades
        self.assertEqual(trade["entry"], D(95))
        self.assertEqual(trade["exit"], D(98))
        self.assertEqual(trade["closed_at"], START+4*MIN)
        self.assertEqual(trade["reason"], "stop_loss")
        self.assertTrue(all(c.accepted for c in result.command_log))

    def test_stop_amend_cancel_and_last_bar_orders(self):
        class Commands(Strategy):
            def on_bar(self, c):
                if c.index == 0:
                    return [submit(kind="stop", price=D(130)),
                            submit(kind="limit", price=D(90))]
                if c.index == 1:
                    stop, limit = c.pending_orders
                    return [Amend(order_id=stop.id, price=D(110)), Cancel(order_id=limit.id)]
                if c.index == 2:
                    return [submit()]
        result = run_backtest(inputs([bar(0), bar(1), bar(2), bar(3, 120)]), Commands)
        self.assertEqual([o["status"] for o in result.orders], ["filled", "cancelled", "pending"])
        self.assertEqual(len(result.trades), 0)
        self.assertEqual(len(result.final_state["positions"]), 1)
        self.assertEqual(len(result.final_state["pending_orders"]), 1)
        self.assertEqual(result.final_state["positions"][0]["entry"], D(120))
        self.assertEqual(result.final_state["positions"][0]["opened_at"], START+4*MIN)

    def test_business_rejection_and_programming_errors(self):
        class InvalidBalance(Strategy):
            def on_bar(self, c):
                if c.index == 0:
                    return [submit(amount="10000"), submit()]
        result = run_backtest(inputs([bar(0), bar(1), bar(2)]), InvalidBalance)
        self.assertFalse(result.command_log[0].accepted)
        self.assertIn("balance", result.command_log[0].reason.lower())
        self.assertTrue(result.command_log[1].accepted)
        self.assertEqual(len(result.orders), 1)
        class Bug(Strategy):
            def on_bar(self, c):
                return ["not a command"]
        with self.assertRaises(TypeError):
            run_backtest(inputs([bar(0), bar(1)]), Bug)

    def test_replay_parity_across_market_models(self):
        for market, exchange, symbol, price, amount, leverage, sides, config in [
            ("linear", "bybit", "BTCUSDT", 100, "100", 3, ("long", "short"), {}),
            ("linear", "bybit", "BTCUSDT", 100, "100", 3, ("long", "short"), {"margin_mode": "cross"}),
            ("spot", "bybit", "BTCUSDT", 100, "100", 1, ("long",), {}),
            ("inverse", "bybit", "BTCUSD", 100000, ".001", 2, ("long", "short"),
             {"balance": D(".01"), "quantity_step": D(1), "min_quantity": D(1)}),
            ("shares", "moex", "SBER", 100, "1000", 2, ("long", "short"),
             {"balance": D(10000), "max_leverage": D(5), "quantity_step": D(10), "min_quantity": D(10)}),
            ("futures", "moex", "RIH4", 100000, "2", 1, ("long", "short"),
             {"balance": D(100000), "contract_margin": D(15000), "tick_value": D(20),
              "price_step": D(10), "quantity_step": D(1), "min_quantity": D(1)}),
        ]:
            for side in sides:
                with self.subTest(market=market, side=side, config=config):
                    candles = [bar(0, price), bar(1, price), bar(2, price), bar(4, price+10)]
                    account_config = AccountConfig(fee_rate=D(".001"), **config)
                    prepared = inputs(candles, market=market, exchange=exchange,
                                      symbol=symbol, config=account_config)
                    run = run_backtest(prepared, lambda: RoundTrip(side, amount, leverage))
                    replay = ReplayEngine(VirtualClock(prepared.dataset.start, prepared.dataset.end),
                                          Exchange(exchange), Timeframe.M1, candles)
                    replay.stream_spec = SimpleNamespace(market=market)
                    replay.initialize_trading(account_config)
                    replay.seek(candles[1].close_time)
                    order = replay.trading.submit(OrderRequest(side=side, margin=D(amount),
                                                               leverage=leverage), candles[1].close_time)
                    replay.seek(candles[2].close_time)
                    replay.trading.request_close(candles[2].close_time, order.id)
                    replay.seek(candles[3].close_time)
                    self.assertEqual(run.equity_history, tuple(replay.equity_history))
                    self.assertEqual(run.final_state["equity"], replay.trading.snapshot()["equity"])
                    self.assertEqual(len(run.trades), 1)
                    self.assertEqual(
                        {k:v for k,v in run.trades[0].items() if k != "order_id"},
                        {k:v for k,v in replay.trading.trades[0].items() if k != "order_id"},
                    )
                    self.assertNotEqual(order.id, run.orders[0]["id"])

    def test_historical_funding_and_mark_are_fixed(self):
        class Hold(Strategy):
            def on_bar(self, c):
                if c.index == 0:
                    return [submit(leverage=2)]
                if c.index == 2:
                    return [Close(position_id=c.positions[0].id)]
        rows = [bar(i) for i in range(5)]
        marks = [MarkBar(close_time=bar(i).close_time, open=D(100), high=D(100),
                         low=D(100), close=D(100)) for i in range(1,5)]
        prepared = inputs(rows, config=AccountConfig(fee_rate=D(0), historical_risk=True),
                          marks=marks, funding=[FundingEvent(time=rows[3].close_time, rate=D(".001"))])
        result = run_backtest(prepared, Hold)
        trade, = result.trades
        self.assertEqual(trade["funding_paid"], D(".2"))
        self.assertEqual(result.final_state["equity"], D("999.8"))
        self.assertEqual(run_backtest(prepared, Hold), result)

    def test_30s_base_and_decimal_context(self):
        rows = [bar(i, 100+i, step=MIN/2) for i in range(4)]
        prepared = inputs(rows, timeframe="30s", start=START+MIN/2)
        expected = run_backtest(prepared, RoundTrip)
        with localcontext() as ctx:
            ctx.prec = 6
            actual = run_backtest(prepared, RoundTrip)
        self.assertEqual(actual, expected)
        self.assertEqual(actual.base_timeframe, Timeframe.S30)

    def test_trailing_and_breakeven_commands(self):
        class Protection(Strategy):
            def __init__(self, mode):
                self.mode = mode
            def on_bar(self, c):
                if c.index == 0:
                    return [submit()]
                if c.index == 2:
                    position = c.positions[0]
                    if self.mode == "trailing":
                        return [SetTrailing(position_id=position.id, percent=D(5))]
                    return [SetBreakeven(position_id=position.id)]
        rows = [bar(0), bar(1), bar(2), bar(3, 110),
                bar(4, 109, low=99, close=108)]
        for mode, expected in (("trailing", D("104.5")), ("breakeven", D(100))):
            with self.subTest(mode=mode):
                result = run_backtest(inputs(rows), lambda: Protection(mode))
                self.assertEqual(result.trades[0]["exit"], expected)
                self.assertTrue(result.command_log[-1].accepted)
                self.assertEqual(result.trades[0]["closed_at"], rows[-1].close_time)

    def test_strategy_cannot_mutate_pending_order_request(self):
        class ChangesRequest(Strategy):
            def on_bar(self, c):
                if c.index == 0:
                    self.request = OrderRequest(side="long", kind="limit", margin=D(100), price=D(95))
                    return [Submit(request=self.request)]
                if c.index == 1:
                    self.request.price = D(105)
        result = run_backtest(inputs([bar(0), bar(1), bar(2), bar(3, low=94)]), ChangesRequest)
        self.assertEqual(result.final_state["positions"][0]["entry"], D(95))

    def test_full_journal_not_limited_to_snapshot(self):
        class Many(Strategy):
            def on_bar(self, c):
                if c.positions:
                    return [Close(position_id=c.positions[0].id)]
                if c.index % 3 == 0:
                    return [submit()]
        rows = [bar(i) for i in range(1+3*105)]
        result = run_backtest(inputs(rows), Many)
        self.assertEqual(len(result.orders), 105)
        self.assertEqual(len(result.trades), 105)
        self.assertEqual(len(result.final_state["trades"]), 100)
