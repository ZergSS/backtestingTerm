from datetime import UTC, datetime, timedelta, timezone
from decimal import Decimal as D
from unittest import TestCase

from pydantic import ValidationError

from app.backtest.data import BacktestInput, FundingEvent, HistoricalDataset, InstrumentKey, MarkBar
from app.models.market import Candle
from app.trading import AccountConfig, RiskTier

NOW = datetime(2024, 1, 1, tzinfo=UTC)
MIN = timedelta(minutes=1)


def bar(i, price=100, zone=UTC, duration=MIN, volume=1):
    start = NOW+i*MIN
    return Candle(open_time=start.astimezone(zone), close_time=(start+duration).astimezone(zone),
                  open=price, high=price, low=price, close=price, volume=volume)


def mark(i, price="100", zone=UTC):
    return MarkBar(close_time=(NOW+i*MIN).astimezone(zone),
                   open=D(price), high=D(price), low=D(price), close=D(price))


def dataset(rows=None, **kwargs):
    values = dict(instrument=InstrumentKey(exchange="bybit", market="linear", symbol="BTCUSDT"),
                  warmup_start=NOW, start=NOW+MIN, end=NOW+5*MIN,
                  candles=[bar(0), bar(1), bar(3)] if rows is None else rows)
    return HistoricalDataset(**{**values, **kwargs})


class BacktestDataTests(TestCase):
    def test_hash_independent_of_order_timezone_and_symbol_case(self):
        other_zone = timezone(timedelta(hours=3))
        first = dataset()
        second = dataset([bar(i, zone=other_zone) for i in (3, 0, 1)],
                         instrument=InstrumentKey(exchange="bybit", market="linear", symbol=" btcusdt "),
                         start=(NOW+MIN).astimezone(other_zone))
        self.assertEqual(first.dataset_id, second.dataset_id)
        self.assertEqual([r.open_time for r in second.candles], [NOW, NOW+MIN, NOW+3*MIN])
        self.assertTrue(all(r.open_time.tzinfo == UTC for r in second.candles))
        self.assertEqual([r.open_time for r in first.warmup_candles()], [NOW])
        self.assertEqual([r.open_time for r in first.trading_candles()], [NOW+MIN, NOW+3*MIN])

    def test_data_id_changes_with_content_or_metadata(self):
        reference = dataset()
        for other in (dataset([bar(0), bar(1, 101), bar(3)]),
                      dataset(end=NOW+6*MIN),
                      dataset(instrument=InstrumentKey(exchange="bybit", market="linear", symbol="ETHUSDT")),
                      dataset(marks=[mark(2)]),
                      dataset([bar(0), bar(1), bar(2), bar(3)])):
            self.assertNotEqual(reference.dataset_id, other.dataset_id)

    def test_reject_duplicate_and_out_of_range_candles(self):
        for rows in ([bar(0), bar(1), bar(1)], [bar(-1), bar(1)], [bar(1), bar(5)],
                     [bar(1, duration=2*MIN)], [bar(1, price=0)], [bar(0)], []):
            with self.subTest(rows=len(rows)), self.assertRaises(ValidationError):
                dataset(rows)
        with self.assertRaises(ValidationError):
            dataset(start=NOW+timedelta(seconds=30))
        with self.assertRaises(ValidationError):
            dataset(start=NOW.replace(tzinfo=None))

    def test_frozen_dataset_and_independent_source_list(self):
        rows = [bar(0), bar(1)]
        data = dataset(rows)
        key = data.dataset_id
        rows.append(bar(2))
        self.assertEqual(len(data.candles), 2)
        with self.assertRaises(ValidationError):
            data.end = NOW+6*MIN
        with self.assertRaises(ValidationError):
            data.candles[0].close = 200
        self.assertEqual(data.dataset_id, key)

    def test_supported_market_combinations(self):
        for exchange, market, symbol in (("bybit", "linear", "BTCUSDT"),
                ("bybit", "spot", "BTCUSDT"), ("bybit", "inverse", "BTCUSD"),
                ("moex", "shares", "SBER"), ("moex", "futures", "RIH4")):
            key = InstrumentKey(exchange=exchange, market=market, symbol=symbol)
            self.assertEqual(key.base_seconds, 60)
        for exchange, market, symbol, tf in (("moex", "linear", "SBER", "1m"),
                ("bybit", "spot", "BTCUSD", "1m"), ("bybit", "inverse", "BTCUSDT", "1m"),
                ("bybit", "spot", "BTCUSDT", "30s"), ("moex", "shares", "SBER", "30s"),
                ("bybit", "linear", "BTCUSDT", "5m")):
            with self.assertRaises(ValidationError):
                InstrumentKey(exchange=exchange, market=market, symbol=symbol, base_timeframe=tf)
        key = InstrumentKey(exchange="bybit", market="linear", symbol="BTCUSDT", base_timeframe="30s")
        self.assertEqual(key.base_seconds, 30)
        self.assertEqual(len(dataset([bar(1, duration=MIN/2)], instrument=key).candles), 1)

    def test_risk_data_canonical_and_detached(self):
        other_zone = timezone(timedelta(hours=-5))
        a = dataset(marks=[mark(2), mark(4)],
                    funding=[FundingEvent(time=NOW+4*MIN, rate=D(".001"))])
        b = dataset(marks=[mark(4, "100.00", other_zone), mark(2, "1e2")],
                    funding=[FundingEvent(time=(NOW+4*MIN).astimezone(other_zone), rate=D(".0010"))])
        self.assertEqual(a.dataset_id, b.dataset_id)
        marks, funding = a.risk_inputs()
        self.assertEqual(funding[NOW+4*MIN], D(".001"))
        marks.clear()
        funding.clear()
        self.assertEqual(len(a.risk_inputs()[0]), 2)
        self.assertEqual(len(a.risk_inputs()[1]), 1)

    def test_freeze_provider_history(self):
        rows = [bar(0), bar(1), bar(3)]
        marks = {NOW+2*MIN: (D(100),)*4, NOW+4*MIN: (D(101),)*4}
        funding = {NOW+4*MIN: D(".001")}
        frozen = HistoricalDataset.from_history(
            instrument=InstrumentKey(exchange="bybit", market="linear", symbol="BTCUSDT"),
            warmup_start=NOW, start=NOW+MIN, end=NOW+5*MIN,
            candles=iter(rows), marks=marks, funding=funding)
        marks.clear()
        funding.clear()
        self.assertEqual(len(frozen.marks), 2)
        self.assertEqual(len(frozen.funding), 1)
        BacktestInput.from_config(frozen, AccountConfig(historical_risk=True))

    def test_missing_marks_and_duplicates_fail(self):
        with self.assertRaises(ValidationError):
            dataset(marks=[mark(2), mark(2)])
        with self.assertRaises(ValidationError):
            dataset(marks=[mark(6)])
        with self.assertRaises(ValidationError):
            dataset(funding=[FundingEvent(time=NOW+2*MIN, rate=D(".001"))])
        event = FundingEvent(time=NOW+2*MIN, rate=D(".001"))
        with self.assertRaises(ValidationError):
            dataset(marks=[mark(2)], funding=[event, event])
        with self.assertRaises(ValidationError):
            BacktestInput.from_config(dataset(marks=[mark(2)]), AccountConfig(historical_risk=True))
        frozen = BacktestInput.from_config(dataset(marks=[mark(2), mark(4)]),
                                           AccountConfig(historical_risk=True))
        self.assertTrue(frozen.account_config().historical_risk)

    def test_fixed_config_and_round_trip(self):
        data = dataset()
        tier = RiskTier(limit=D(10000), maintenance_rate=D(".005"), max_leverage=D(10))
        config = AccountConfig(balance=D("1000.000"), risk_tiers=[tier], use_risk_tiers=True)
        a = BacktestInput.from_config(data, config)
        config.risk_tiers[0].limit = D(20000)
        config.balance = D(2000)
        restored = a.account_config()
        self.assertEqual(restored.balance, D(1000))
        self.assertEqual(restored.risk_tiers[0].limit, D(10000))
        restored.risk_tiers.clear()
        self.assertEqual(len(a.account_config().risk_tiers), 1)
        self.assertEqual(a.input_id,
                         BacktestInput.model_validate_json(a.model_dump_json()).input_id)
        self.assertNotEqual(a.input_id, BacktestInput.from_config(data, config).input_id)
        self.assertEqual(a.dataset.dataset_id, data.dataset_id)
        equivalent = AccountConfig(balance=D("1e3"), risk_tiers=[RiskTier(
            limit=D("10000.0"), maintenance_rate=D(".0050"), max_leverage=D("10.0"))],
            use_risk_tiers=True)
        self.assertEqual(a.input_id, BacktestInput.from_config(data, equivalent).input_id)

    def test_invalid_risk_config(self):
        with self.assertRaises(ValidationError):
            BacktestInput.from_config(dataset(), AccountConfig(use_risk_tiers=True))
        for market, symbol, exchange in (("spot", "BTCUSDT", "bybit"),
                                         ("inverse", "BTCUSD", "bybit"),
                                         ("shares", "SBER", "moex"),
                                         ("futures", "RIH4", "moex")):
            data = dataset(instrument=InstrumentKey(exchange=exchange, market=market, symbol=symbol))
            with self.assertRaises(ValidationError):
                BacktestInput.from_config(data, AccountConfig(historical_risk=True))
        with self.assertRaises(ValidationError):
            BacktestInput.from_config(data, AccountConfig())
        BacktestInput.from_config(data, AccountConfig(contract_margin=D(50),
                                                      tick_value=D(2), price_step=D(1)))
