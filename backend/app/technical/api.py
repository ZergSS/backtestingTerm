"""Bounded, source-aligned indicator API over caller-supplied closed candles."""
from typing import Annotated, Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator

from app.models.market import Candle, Exchange
from app.technical import (
    ATR, DMI, EMA, Ichimoku, MACD, RMA, RSI, RVOL, SMA, VWAP, WMA,
    BollingerBands, LogVolatility, Volume, calendar_day_key,
    VolumeDeltaEstimate, CumulativeDeltaEstimate,
)

Period = Annotated[int, Field(strict=True, ge=1, le=500)]


class Spec(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: str = Field(min_length=1, max_length=64)


class PeriodSpec(Spec):
    kind: Literal["sma", "ema", "wma", "rma", "rsi", "atr", "rvol", "volatility"]
    period: Period | None = None


class MACDSpec(Spec):
    kind: Literal["macd"]
    fast: Period = 12
    slow: Period = 26
    signal: Period = 9

    @model_validator(mode="after")
    def check_periods(self):
        if self.fast >= self.slow:
            raise ValueError("MACD fast period must be smaller than slow period")
        return self


class DMISpec(Spec):
    kind: Literal["dmi"]
    period: Period = 14
    adx_period: Period = 14


class BollingerSpec(Spec):
    kind: Literal["bollinger"]
    period: Period = 20
    multiplier: float = Field(default=2, ge=0, le=20, allow_inf_nan=False)


class SimpleSpec(Spec):
    kind: Literal["volume", "vwap", "delta_estimate", "cvd_estimate"]


class IchimokuSpec(Spec):
    kind: Literal["ichimoku"]
    tenkan: Period = 9
    kijun: Period = 26
    span_b: Period = 52
    displacement: Period = 26


IndicatorSpec = Annotated[
    PeriodSpec | MACDSpec | DMISpec | BollingerSpec | SimpleSpec | IchimokuSpec,
    Field(discriminator="kind"),
]


class IndicatorRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    exchange: Exchange
    as_of: AwareDatetime
    bars: list[Candle] = Field(max_length=20000)
    indicators: list[IndicatorSpec] = Field(min_length=1, max_length=14)

    @model_validator(mode="after")
    def check_inputs(self):
        ids = [spec.id for spec in self.indicators]
        if len(set(ids)) != len(ids):
            raise ValueError("Duplicate indicator id")
        previous = None
        for bar in self.bars:
            if bar.close_time > self.as_of:
                raise ValueError("Only closed candles at as_of are allowed")
            if previous is not None and bar.open_time < previous:
                raise ValueError("Candles must be ordered and nonoverlapping")
            previous = bar.close_time
        return self


def indicator_state(spec: IndicatorSpec, exchange: Exchange):
    """Return line names and one closed-candle update callback."""
    if isinstance(spec, PeriodSpec):
        kind = spec.kind
        n = spec.period if spec.period is not None else (14 if kind in ("rma", "rsi", "atr") else 20)
        if kind == "atr":
            state = ATR(n)
            return ("value",), lambda b: (state.update(b.high,b.low,b.close),)
        if kind == "rvol":
            state = RVOL(n)
            return ("value",), lambda b: (state.update(b.volume),)
        state = {"sma": SMA, "ema": EMA, "wma": WMA, "rma": RMA, "rsi": RSI,
                 "volatility": LogVolatility}[kind](n)
        return ("value",), lambda b: (state.update(b.close),)
    if isinstance(spec, MACDSpec):
        state = MACD(spec.fast,spec.slow,spec.signal)
        def update(b):
            p = state.update(b.close)
            return p.macd,p.signal,p.histogram
        return ("macd","signal","histogram"), update
    if isinstance(spec, DMISpec):
        state = DMI(spec.period,spec.adx_period)
        def update(b):
            p = state.update(b.high,b.low,b.close)
            return p.plus_di,p.minus_di,p.adx
        return ("plus_di","minus_di","adx"), update
    if isinstance(spec, BollingerSpec):
        state = BollingerBands(spec.period,spec.multiplier)
        def update(b):
            p = state.update(b.close)
            return p.basis,p.upper,p.lower
        return ("basis","upper","lower"), update
    if isinstance(spec, IchimokuSpec):
        state = Ichimoku(spec.tenkan,spec.kijun,spec.span_b,spec.displacement)
        def update(b):
            p = state.update(b.high,b.low,b.close)
            return p.tenkan,p.kijun,p.span_a,p.span_b,p.chikou,p.cloud_a,p.cloud_b
        return ("tenkan","kijun","span_a","span_b","chikou","cloud_a","cloud_b"), update
    if spec.kind == "volume":
        state = Volume()
        return ("value",), lambda b: (state.update(b.volume),)
    if spec.kind in ("delta_estimate", "cvd_estimate"):
        state = VolumeDeltaEstimate() if spec.kind == "delta_estimate" else CumulativeDeltaEstimate()
        return ("value",), lambda b: (state.update(b.open,b.high,b.low,b.close,b.volume),)
    state = VWAP()
    return ("value",), lambda b: (
        state.update(b.high,b.low,b.close,b.volume,session=calendar_day_key(exchange,b.open_time)),
    )


def calculate_indicators(body: IndicatorRequest):
    result = {}
    for spec in body.indicators:
        names, update = indicator_state(spec,body.exchange)
        lines = {name: [] for name in names}
        for bar in body.bars:
            for name, value in zip(names,update(bar),strict=True):
                lines[name].append(value)
        result[spec.id] = {"kind": spec.kind, "lines": lines}
    return {"bars": len(body.bars), "as_of": body.as_of, "indicators": result}
