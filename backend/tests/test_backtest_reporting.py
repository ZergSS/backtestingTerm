import csv
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal as D, localcontext
from io import StringIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from app.backtest.data import BacktestInput, HistoricalDataset, InstrumentKey, StrategySpec
from app.backtest.reporting import CSV_KINDS, build_report, write_report_directory
from app.backtest.runner import Close, Strategy, Submit, run_backtest
from app.models.market import Candle
from app.statistics import report
from app.trading import AccountConfig, OrderRequest

START = datetime(2024, 1, 1, tzinfo=UTC)
MIN = timedelta(minutes=1)


def prepare(prices, *, market="linear", exchange="bybit", symbol="BTCUSDT", config=None):
    rows = tuple(Candle(open_time=START+i*MIN, close_time=START+(i+1)*MIN,
                        open=p, high=p, low=p, close=p, volume=10)
                 for i, p in enumerate(prices))
    data = HistoricalDataset(instrument=InstrumentKey(exchange=exchange, market=market, symbol=symbol),
                             warmup_start=START, start=START, end=START+len(rows)*MIN, candles=rows)
    return BacktestInput.from_config(data, config or AccountConfig())


def submit(amount=100, **kw):
    return Submit(request=OrderRequest(side="long", margin=D(amount), **kw))


def csv_records(result, kind):
    payload = result.csv(kind)
    assert payload.startswith(b"\xef\xbb\xbf")
    return list(csv.DictReader(StringIO(payload.decode("utf-8-sig"))))


class RoundTrip(Strategy):
    def on_bar(self, c):
        if c.index == 0:
            return [submit()]
        if c.index == 1:
            return [Close(position_id=c.positions[0].id)]


class BacktestReportingTests(TestCase):
    def test_closed_and_open_pnl_are_distinct(self):
        class OpenAfterClose(Strategy):
            def on_bar(self, c):
                if c.index == 0:
                    return [submit()]
                if c.index == 1:
                    return [Close(position_id=c.positions[0].id)]
                if c.index == 2:
                    return [submit()]
        prepared = prepare([100, 100, 110, 110, 120])
        run = run_backtest(prepared, OpenAfterClose)
        result = build_report(run)
        a = result.account
        self.assertEqual(len(result.trades), 1)
        self.assertEqual(len(result.open_positions), 1)
        self.assertEqual(a["closed_net_pnl"], run.trades[0]["net_pnl"])
        self.assertEqual(a["final_equity"], run.final_state["equity"])
        self.assertEqual(a["equity_change"], a["final_equity"]-a["initial_balance"])
        self.assertEqual(a["equity_change_not_in_closed_trades"], a["unrealized_pnl"]-a["open_entry_fees"])
        self.assertEqual(a["total_commissions"], a["closed_commissions"]+a["open_entry_fees"])
        self.assertEqual(result.statistics, report(run.trades, run.equity_history, D(1000)))
        self.assertEqual(result.statistics["long"]["trade_count"], 1)
        self.assertEqual(result.statistics["short"]["trade_count"], 0)

    def test_partial_executions_not_unique_lots(self):
        class Partial(Strategy):
            def on_bar(self, c):
                if c.index == 0:
                    return [submit(200)]
                if c.index == 1:
                    return [Close(position_id=c.positions[0].id, fraction=D(".5"))]
                if c.index == 2:
                    return [Close(position_id=c.positions[0].id)]
        result = build_report(run_backtest(prepare([100]*4), Partial))
        self.assertEqual(result.execution["closed_execution_count"], 2)
        self.assertEqual(result.execution["unique_lots_with_closed_executions"], 1)
        self.assertEqual(result.statistics["overall"]["trade_count"], 2)
        self.assertEqual([t["execution_number"] for t in result.trades], [1,2])
        self.assertEqual(result.execution["open_position_count"], 0)

    def test_metadata_market_conventions(self):
        for exchange, market, symbol, currency, periods, zone, config in [
            ("bybit", "linear", "BTCUSDT", "USDT", 365, "UTC", {}),
            ("bybit", "spot", "BTCUSDT", "USDT", 365, "UTC", {}),
            ("bybit", "inverse", "BTCUSD", "BTC", 365, "UTC", {}),
            ("moex", "shares", "SBER", "RUB", 252, "Europe/Moscow", {}),
            ("moex", "futures", "RIH4", "RUB", 252, "Europe/Moscow",
             {"contract_margin": D(50), "tick_value": D(1), "price_step": D(1)}),
        ]:
            with self.subTest(exchange=exchange, market=market):
                prepared = prepare([100], exchange=exchange, market=market, symbol=symbol,
                                   config=AccountConfig(**config))
                run = run_backtest(prepared, Strategy)
                result = build_report(run)
                self.assertEqual(result.metadata["currency"], currency)
                self.assertEqual(result.metadata["timezone"], zone)
                self.assertEqual(result.statistics["annual_periods"], periods)
                self.assertEqual(result.metadata["dataset_id"], prepared.dataset.dataset_id)
                self.assertEqual(result.metadata["input_id"], prepared.input_id)
                self.assertEqual(result.metadata["as_of"], run.observed_through)

    def test_strategy_identity_and_deterministic_json(self):
        prepared = prepare([100, 100, 110])
        a = StrategySpec.from_parameters("round-trip", "1", {"size": 100, "mode": "market"})
        b = StrategySpec.from_parameters("round-trip", "1", {"mode": "market", "size": 100})
        first = build_report(run_backtest(prepared, RoundTrip, strategy_spec=a))
        again = build_report(run_backtest(prepared, RoundTrip, strategy_spec=b))
        self.assertEqual(first.to_json(), again.to_json())
        self.assertIsNotNone(first.metadata["run_id"])
        for spec in (StrategySpec.from_parameters("round-trip", "2", a.parameters()),
                     StrategySpec.from_parameters("round-trip", "1", {"size": 200})):
            different = build_report(run_backtest(prepared, RoundTrip, strategy_spec=spec))
            self.assertNotEqual(first.metadata["run_id"], different.metadata["run_id"])
            self.assertEqual(first.metadata["input_id"], different.metadata["input_id"])
        anonymous = build_report(run_backtest(prepared, RoundTrip))
        self.assertIsNone(anonymous.metadata["run_id"])
        data = json.loads(first.to_json())
        self.assertIsInstance(data["account"]["final_equity"], str)
        self.assertEqual(D(data["account"]["final_equity"]), first.account["final_equity"])
        self.assertEqual(data["metadata"]["strategy_parameters"], a.parameters())
        self.assertEqual(data["trades"][0]["opened_at"], (START+2*MIN).isoformat())

    def test_full_journal_and_equity_exports(self):
        class Many(Strategy):
            def on_bar(self, c):
                if c.positions:
                    return [Close(position_id=c.positions[0].id)]
                if c.index < 315 and c.index % 3 == 0:
                    return [submit(10)]
        prepared = prepare([100]*2100)
        run = run_backtest(prepared, Many)
        result = build_report(run)
        self.assertEqual(len(run.final_state["trades"]), 100)
        self.assertEqual(len(result.trades), 105)
        rows = csv_records(result, "trades")
        self.assertEqual(len(rows), 105)
        self.assertEqual(rows[-1]["execution_number"], "105")
        self.assertEqual(rows[-1]["dataset_id"], prepared.dataset.dataset_id)
        self.assertEqual(len(csv_records(result, "equity")), 2101)
        self.assertEqual(len(csv_records(result, "orders")), 105)
        self.assertEqual(len(csv_records(result, "commands")), 210)
        stats = {(r["scope"],r["metric"]):r["value"] for r in csv_records(result, "statistics")}
        self.assertEqual(stats["overall","trade_count"], "105")
        self.assertEqual(stats["account","sample_count"], "2101")
        self.assertEqual(stats["account_state","final_equity"], format(result.account["final_equity"], "f"))
        self.assertEqual(stats["order_status","filled"], "105")

    def test_rejections_pending_and_command_parameters(self):
        class Pending(Strategy):
            def on_bar(self, c):
                return [submit(10000), submit(kind="limit", price=D(90))]
        prepared = prepare([100])
        spec = StrategySpec.from_parameters("=1+1", "1", {})
        result = build_report(run_backtest(prepared, Pending, strategy_spec=spec))
        self.assertEqual(result.execution["order_count"], 1)
        self.assertEqual(result.execution["pending_order_count"], 1)
        self.assertEqual(result.execution["rejected_command_count"], 1)
        self.assertEqual(result.execution["accepted_command_count"], 1)
        self.assertEqual(result.commands[0]["parameters"]["request"]["margin"], "10000")
        self.assertEqual(result.commands[1]["target_id"], result.pending_orders[0]["id"])
        rows = csv_records(result, "commands")
        self.assertEqual(rows[0]["strategy_name"], "'=1+1")
        self.assertEqual(json.loads(rows[1]["parameters_json"])["request"]["price"], "90")

    def test_empty_stats_and_export_no_overwrite(self):
        result = build_report(run_backtest(prepare([100]), Strategy))
        data = json.loads(result.to_json())
        self.assertIsNone(data["statistics"]["overall"]["profit_factor"])
        self.assertIsNone(data["statistics"]["sharpe_ratio"])
        self.assertEqual(data["statistics"]["overall"]["trade_count"], 0)
        self.assertEqual(csv_records(result, "trades"), [])
        with TemporaryDirectory() as directory:
            write_report_directory(result, directory)
            p = Path(directory)
            self.assertEqual((p/"report.json").read_bytes(), result.to_json())
            self.assertEqual({f.name for f in p.iterdir()}, {"report.json", *(f"{k}.csv" for k in CSV_KINDS)})
            with self.assertRaises(FileExistsError):
                write_report_directory(result, directory)

    def test_report_independent_of_context_and_detached(self):
        run = run_backtest(prepare([100, 100, 110]), RoundTrip)
        expected = build_report(run)
        with localcontext() as ctx:
            ctx.prec = 6
            other = build_report(run)
        self.assertEqual(expected.to_json(), other.to_json())
        other.trades[0]["net_pnl"] = D(0)
        self.assertEqual(expected.trades[0]["net_pnl"], run.trades[0]["net_pnl"])
        corrupt = replace(run, equity_history=run.equity_history[:-1])
        with self.assertRaisesRegex(ValueError, "Inconsistent"):
            build_report(corrupt)
