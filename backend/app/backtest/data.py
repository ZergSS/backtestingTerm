"""Immutable, content-addressed input for an offline backtest.

Only complete base candles supplied by the caller are accepted. No network
access, synthetic gap filling, or dependence on the system clock.
"""
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from hashlib import sha256
import json
from typing import Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, field_validator, model_validator

from app.models.market import Candle, Exchange, Timeframe
from app.trading import AccountConfig

SCHEMA_VERSION = 1
Market = Literal["linear", "spot", "inverse", "shares", "futures"]


def _utc(value: datetime) -> datetime:
    if value.utcoffset() is None:
        raise ValueError("Expected timezone-aware timestamp")
    return value.astimezone(UTC)


def _decimal(value: Decimal) -> str:
    """Canonical decimal without rounding using the ambient decimal context."""
    if not value.is_finite():
        raise ValueError("Nonfinite decimal")
    if not value:
        return "0"
    sign, digits, exponent = value.as_tuple()
    digits = list(digits)
    while digits[-1] == 0:
        digits.pop()
        exponent += 1
    return ("-" if sign else "") + "".join(map(str, digits)) + "e" + str(exponent)


def _canonical(value):
    if isinstance(value, Decimal):
        return _decimal(value)
    if isinstance(value, datetime):
        return _utc(value).isoformat()
    if isinstance(value, float) and value == 0:
        return 0.0
    if isinstance(value, dict):
        return {key: _canonical(item) for key, item in value.items()}
    if isinstance(value, (tuple, list)):
        return [_canonical(item) for item in value]
    return value


def _json(value) -> str:
    return json.dumps(_canonical(value), sort_keys=True, separators=(",", ":"), allow_nan=False)


class FrozenModel(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", allow_inf_nan=False)


class InstrumentKey(FrozenModel):
    exchange: Exchange
    market: Market
    symbol: str
    base_timeframe: Literal[Timeframe.M1, Timeframe.S30] = Timeframe.M1

    @field_validator("symbol")
    @classmethod
    def normalize_symbol(cls, value):
        value = value.strip().upper()
        if not value:
            raise ValueError("Empty symbol")
        return value

    @model_validator(mode="after")
    def validate_market(self):
        if self.exchange == Exchange.BYBIT:
            suffix = {"linear": "USDT", "spot": "USDT", "inverse": "USD"}.get(self.market)
            if suffix is None or not self.symbol.endswith(suffix) or self.symbol == suffix:
                raise ValueError("Unsupported Bybit market or settlement currency")
        elif self.market not in ("shares", "futures"):
            raise ValueError("Unsupported MOEX market")
        if self.base_timeframe == Timeframe.S30 and (
            self.exchange != Exchange.BYBIT or self.market != "linear"
        ):
            raise ValueError("30s requires Bybit USDT Linear")
        return self

    @property
    def base_seconds(self):
        return 30 if self.base_timeframe == Timeframe.S30 else 60


def normalize_period(instrument: InstrumentKey, warmup_start: datetime, start: datetime,
                     end: datetime) -> tuple[datetime, datetime, datetime]:
    """The same UTC/alignment contract for preparation and frozen datasets."""
    times = tuple(_utc(t) for t in (warmup_start, start, end))
    warmup_start, start, end = times
    if not warmup_start <= start < end:
        raise ValueError("Expected warmup_start <= start < end")
    if any(t.microsecond or t.second % instrument.base_seconds for t in times):
        raise ValueError("Period boundaries must align to the base timeframe")
    return warmup_start, start, end


class MarkBar(FrozenModel):
    close_time: AwareDatetime
    open: Decimal = Field(gt=0)
    high: Decimal = Field(gt=0)
    low: Decimal = Field(gt=0)
    close: Decimal = Field(gt=0)

    @field_validator("close_time")
    @classmethod
    def normalize_time(cls, value):
        return _utc(value)

    @model_validator(mode="after")
    def validate_ohlc(self):
        if self.low > min(self.open, self.close) or self.high < max(self.open, self.close):
            raise ValueError("Invalid Mark Price OHLC")
        return self


class FundingEvent(FrozenModel):
    time: AwareDatetime
    rate: Decimal

    @field_validator("time")
    @classmethod
    def normalize_time(cls, value):
        return _utc(value)


class HistoricalDataset(FrozenModel):
    """Fixed history; warmup closes <= start, trading opens >= start."""
    instrument: InstrumentKey
    warmup_start: AwareDatetime
    start: AwareDatetime
    end: AwareDatetime
    candles: tuple[Candle, ...]
    marks: tuple[MarkBar, ...] = ()
    funding: tuple[FundingEvent, ...] = ()

    @field_validator("warmup_start", "start", "end")
    @classmethod
    def normalize_time(cls, value):
        return _utc(value)

    @model_validator(mode="after")
    def validate_history(self):
        seconds = self.instrument.base_seconds
        delta = timedelta(seconds=seconds)

        def aligned(time):
            return not time.microsecond and time.second % seconds == 0

        normalize_period(self.instrument, self.warmup_start, self.start, self.end)

        rows = []
        previous = self.warmup_start
        has_trading = False
        for row in sorted(self.candles, key=lambda row: row.open_time):
            # Revalidate and detach from the supplier; normalize timezones.
            row = Candle.model_validate({
                **row.model_dump(),
                "open_time": _utc(row.open_time),
                "close_time": _utc(row.close_time),
            })
            if row.open_time < previous or row.close_time > self.end:
                raise ValueError("Duplicate, overlapping or out-of-range candle")
            if not aligned(row.open_time) or row.close_time - row.open_time != delta:
                raise ValueError("Invalid base candle interval")
            if min(row.open, row.high, row.low, row.close) <= 0:
                raise ValueError("Nonpositive trading price")
            has_trading |= row.open_time >= self.start
            rows.append(row)
            previous = row.close_time
        if not has_trading:
            raise ValueError("No complete trading candles in period")
        object.__setattr__(self, "candles", tuple(rows))

        marks = tuple(sorted(self.marks, key=lambda row: row.close_time))
        funding = tuple(sorted(self.funding, key=lambda row: row.time))
        if (marks or funding) and (
            self.instrument.market != "linear" or seconds != 60
        ):
            raise ValueError("Historical risk requires Bybit Linear 1m data")
        mark_times = set()
        for row in marks:
            if row.close_time in mark_times:
                raise ValueError("Duplicate Mark Price")
            if not self.warmup_start < row.close_time <= self.end or not aligned(row.close_time):
                raise ValueError("Mark Price outside aligned history")
            mark_times.add(row.close_time)
        funding_times = set()
        for row in funding:
            if row.time in funding_times:
                raise ValueError("Duplicate funding event")
            if not self.start < row.time <= self.end:
                raise ValueError("Funding event outside trading period")
            if row.time not in mark_times:
                raise ValueError("Missing Mark Price at funding timestamp")
            funding_times.add(row.time)
        object.__setattr__(self, "marks", marks)
        object.__setattr__(self, "funding", funding)
        return self

    @classmethod
    def from_history(cls, *, instrument, warmup_start, start, end, candles,
                     marks=None, funding=None):
        """Freeze results of HistoryLoader.load and bybit_risk.historical_risk."""
        return cls(instrument=instrument, warmup_start=warmup_start, start=start,
                   end=end, candles=tuple(candles),
                   marks=tuple(MarkBar(close_time=t, open=o, high=h, low=l, close=c)
                               for t, (o, h, l, c) in (marks or {}).items()),
                   funding=tuple(FundingEvent(time=t, rate=r)
                                 for t, r in (funding or {}).items()))

    def warmup_candles(self):
        return (row for row in self.candles if row.close_time <= self.start)

    def trading_candles(self):
        return (row for row in self.candles if row.open_time >= self.start)

    @property
    def dataset_id(self) -> str:
        # Stream records instead of serializing an entire large history at once.
        digest = sha256()
        header = {
            "schema": SCHEMA_VERSION, "instrument": self.instrument.model_dump(),
            "warmup_start": self.warmup_start, "start": self.start, "end": self.end,
        }
        digest.update((_json(header) + "\n").encode())
        for kind, records in (("candle", self.candles), ("mark", self.marks), ("funding", self.funding)):
            for row in records:
                digest.update((_json([kind, row.model_dump()]) + "\n").encode())
        return digest.hexdigest()

    def risk_inputs(self):
        """Fresh mutable dictionaries for an individual TradingEngine instance."""
        return (
            {m.close_time: (m.open, m.high, m.low, m.close) for m in self.marks},
            {f.time: f.rate for f in self.funding},
        )


class StrategySpec(FrozenModel):
    """Declared strategy identity; the caller must version the actual implementation."""
    name: str
    version: str
    parameters_json: str = "{}"

    @field_validator("name", "version")
    @classmethod
    def nonempty(cls, value):
        value = value.strip()
        if not value:
            raise ValueError("Strategy name and version are required")
        return value

    @field_validator("parameters_json")
    @classmethod
    def canonical_parameters(cls, value):
        params = json.loads(value)
        if not isinstance(params, dict):
            raise ValueError("Strategy parameters must be a JSON object")
        return json.dumps(params, sort_keys=True, separators=(",", ":"), allow_nan=False)

    @classmethod
    def from_parameters(cls, name: str, version: str, parameters: dict):
        return cls(name=name, version=version, parameters_json=_json(parameters))

    def parameters(self) -> dict:
        return json.loads(self.parameters_json)


def validate_account_settings(instrument: InstrumentKey, config: AccountConfig):
    """Reject unsupported market/config combinations before any history fetch."""
    market = instrument.market
    if market in ("spot", "inverse", "futures") and (
        config.historical_risk or config.use_risk_tiers or config.funding_rate
        or config.margin_mode != "isolated"
    ):
        raise ValueError("Unsupported derivatives risk settings for market")
    if market == "shares" and (
        config.historical_risk or config.use_risk_tiers or config.funding_rate
    ):
        raise ValueError("MOEX shares use scenario margin")
    if market == "futures" and not (
        config.contract_margin and config.tick_value and config.price_step
    ):
        raise ValueError("Futures require GO, tick size and tick value")
    if config.use_risk_tiers and not config.risk_tiers:
        raise ValueError("Risk tiers enabled without fixed tiers")
    if config.historical_risk and (market != "linear" or instrument.base_seconds != 60):
        raise ValueError("Historical risk requires Bybit Linear 1m")


class BacktestInput(FrozenModel):
    dataset: HistoricalDataset
    account_config_json: str

    @classmethod
    def from_config(cls, dataset: HistoricalDataset, config: AccountConfig):
        return cls(dataset=dataset, account_config_json=_json(config.model_dump()))

    @field_validator("account_config_json")
    @classmethod
    def canonical_config(cls, value):
        config = AccountConfig.model_validate_json(value)
        return _json(config.model_dump())

    @model_validator(mode="after")
    def validate_config(self):
        config = self.account_config()
        validate_account_settings(self.dataset.instrument, config)
        if config.historical_risk:
            times = {row.close_time for row in self.dataset.marks}
            for row in self.dataset.trading_candles():
                if row.close_time not in times:
                    raise ValueError(f"Missing historical Mark Price at {row.close_time.isoformat()}")
        return self

    def account_config(self) -> AccountConfig:
        """Each run owns a newly validated config, including nested risk tiers."""
        return AccountConfig.model_validate_json(self.account_config_json)

    def identities(self) -> tuple[str, str]:
        # Hash the history once when both identifiers are needed.
        dataset_id = self.dataset.dataset_id
        return dataset_id, self.input_id_for_dataset(dataset_id)

    def input_id_for_dataset(self, dataset_id: str) -> str:
        # Caller must supply the identity of this same immutable dataset.
        return sha256(_json([SCHEMA_VERSION, dataset_id,
                            self.account_config_json]).encode()).hexdigest()

    @property
    def input_id(self) -> str:
        # Strategy identity and signal timeframe are separate, future run metadata.
        return self.identities()[1]
