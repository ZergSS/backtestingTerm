"""Trusted Python SDK shared by visual and Python-authored strategies.

No eval, imports from arbitrary source, or sandbox here. An isolated runner
must host untrusted editor code; local trusted strategies can be imported.
"""
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import datetime

from app.backtest.data import BacktestInput, InstrumentKey, StrategySpec
from app.backtest.runner import (
    Amend, BarContext, Cancel, Close, Command, SetBreakeven, SetProtection,
    SetTrailing, Strategy, Submit, run_backtest,
)
from app.models.market import Candle, Timeframe
from app.technical import ClosedTimeframeBar, ClosedTimeframeStream
from app.trading import OrderRequest

SDK_VERSION = "1"


@dataclass(frozen=True, slots=True)
class StrategyEnvironment:
    instrument: InstrumentKey
    signal_timeframe: Timeframe
    start: datetime
    require_full_coverage: bool = False


@dataclass(frozen=True, slots=True)
class SignalContext:
    """Current closed signal bar plus read-only account on the base close."""
    index: int
    bar: ClosedTimeframeBar
    account: BarContext

    @property
    def candle(self) -> Candle:
        return self.bar.candle

    @property
    def time(self) -> datetime:
        return self.bar.available_at


class SignalStrategy(Strategy):
    """Subclass and implement on_signal_warmup/on_signal for one signal timeframe.

    Intermediate base bars never invoke on_signal. If multiple buckets become
    available on one base close, earlier buckets update state without trading;
    only the latest can issue commands. No orders on warmup/elapsed pre-start.
    """
    def __init__(self, environment: StrategyEnvironment):
        self.environment = environment
        self._stream = ClosedTimeframeStream(
            environment.instrument.exchange, environment.signal_timeframe,
            environment.instrument.base_seconds,
            require_full_coverage=environment.require_full_coverage,
        )
        self._index = -1

    def on_signal_warmup(self, bar: ClosedTimeframeBar) -> None:
        pass

    def on_signal(self, context: SignalContext) -> Iterable[Command] | None:
        return None

    def _warm(self, bar: ClosedTimeframeBar):
        self._index += 1
        if self.on_signal_warmup(bar) is not None:
            raise ValueError("Signal warmup must not return trading commands")

    def on_warmup(self, candle: Candle):
        for bar in self._stream.ingest(candle):
            self._warm(bar)

    def on_bar(self, context: BarContext):
        values = self._stream.ingest(context.candle)
        if not values:
            return None
        for bar in values[:-1]:
            self._warm(bar)
        latest = values[-1]
        if latest.candle.close_time <= self.environment.start:
            self._warm(latest)
            return None
        self._index += 1
        return self.on_signal(SignalContext(self._index, latest, context))


def run_strategy(
    inputs: BacktestInput,
    factory: Callable[[StrategyEnvironment], SignalStrategy],
    *, signal_timeframe: Timeframe | str | None = None,
    require_full_coverage: bool = False, strategy_spec: StrategySpec | None = None,
    cancelled: Callable[[],bool] | None = None, progress: Callable[[int],None] | None = None,
):
    """Execute a fresh trusted strategy over a fixed historical input."""
    frame = Timeframe(signal_timeframe or inputs.dataset.instrument.base_timeframe)
    environment = StrategyEnvironment(inputs.dataset.instrument, frame, inputs.dataset.start,
                                      require_full_coverage)

    def fresh():
        strategy = factory(environment)
        if not isinstance(strategy, SignalStrategy) or strategy.environment != environment:
            raise ValueError("Strategy factory must return a fresh SDK SignalStrategy for this environment")
        return strategy

    # Coverage policy is part of the reproducibility identity.
    if strategy_spec is not None:
        strategy_spec = StrategySpec.from_parameters(
            strategy_spec.name, strategy_spec.version,
            {**strategy_spec.parameters(), "sdk_version": SDK_VERSION,
             "require_full_coverage": require_full_coverage},
        )
    return run_backtest(inputs, fresh, strategy_spec=strategy_spec, signal_timeframe=frame,
                        cancelled=cancelled, progress=progress)


__all__ = ["SDK_VERSION", "StrategyEnvironment", "SignalContext", "SignalStrategy", "run_strategy",
           "Submit", "Close", "Cancel", "Amend", "SetProtection", "SetTrailing",
           "SetBreakeven", "OrderRequest"]
