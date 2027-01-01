"""Offline execution of trusted, deterministic closed-base-bar strategies.

This is an internal Core interface, not a sandbox or user-code execution service.
The callback gets only the current closed candle and a read-only account view.
"""
from collections.abc import Callable, Iterable
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta
from decimal import Context, Decimal as D, ROUND_HALF_EVEN, localcontext
from itertools import count
from hashlib import sha256
import json
from typing import Protocol

from pydantic import Field

from app.backtest.data import BacktestInput, FrozenModel, InstrumentKey, StrategySpec, validate_account_settings
from app.execution import create_trading_engine, equity_point
from app.models.market import Candle, Timeframe
from app.statistics import EquityPoint
from app.trading import AccountConfig, OrderRequest, ProtectionMode, TradingEngine

EXECUTION_VERSION = "candle-v1"


class BacktestCancelled(Exception):
    """Cooperative cancellation; never return a partial run as completed."""



class Submit(FrozenModel):
    request: OrderRequest


class Cancel(FrozenModel):
    order_id: str = Field(min_length=1)


class Amend(FrozenModel):
    order_id: str = Field(min_length=1)
    price: D = Field(gt=0)


class Close(FrozenModel):
    position_id: str = Field(min_length=1)
    fraction: D = Field(default=D(1), gt=0, le=1)


class SetProtection(FrozenModel):
    position_id: str = Field(min_length=1)
    stop_loss: D | None = Field(default=None, gt=0)
    take_profit: D | None = Field(default=None, gt=0)
    sl_mode: ProtectionMode = "price"
    tp_mode: ProtectionMode = "price"


class SetTrailing(FrozenModel):
    position_id: str = Field(min_length=1)
    percent: D | None = Field(default=None, gt=0, lt=100)


class SetBreakeven(FrozenModel):
    position_id: str = Field(min_length=1)


Command = Submit | Cancel | Amend | Close | SetProtection | SetTrailing | SetBreakeven


@dataclass(frozen=True, slots=True)
class PositionView:
    id: str
    side: str
    entry: D
    quantity: D
    margin: D
    leverage: int
    stop_loss: D | None
    take_profit: D | None
    trailing_stop: D | None
    close_pending: bool


@dataclass(frozen=True, slots=True)
class OrderView:
    id: str
    side: str
    kind: str
    margin: D
    leverage: int
    price: D | None
    created_at: datetime


@dataclass(frozen=True, slots=True)
class BarContext:
    index: int
    candle: Candle
    equity: D
    balance: D
    cash: D
    available: D
    mark_price: D | None
    positions: tuple[PositionView, ...]
    pending_orders: tuple[OrderView, ...]

    @property
    def time(self) -> datetime:
        return self.candle.close_time


class ClosedBarStrategy(Protocol):
    def on_warmup(self, candle: Candle) -> None: ...
    def on_bar(self, context: BarContext) -> Iterable[Command] | None: ...


class Strategy:
    """Optional convenience base for trusted internal test strategies."""
    def on_warmup(self, candle: Candle) -> None:
        pass

    def on_bar(self, context: BarContext) -> Iterable[Command] | None:
        return None


@dataclass(frozen=True, slots=True)
class CommandOutcome:
    time: datetime
    index: int
    action: str
    target_id: str | None
    accepted: bool
    reason: str | None = None
    parameters_json: str = "{}"


@dataclass(frozen=True, slots=True)
class BacktestRun:
    """Detached per-run execution result, consumed by the analytics layer."""
    dataset_id: str
    input_id: str
    execution_version: str
    base_timeframe: Timeframe
    start: datetime
    end: datetime
    observed_through: datetime
    warmup_bars: int
    processed_bars: int
    equity_history: tuple[EquityPoint, ...]
    orders: tuple[dict, ...]
    trades: tuple[dict, ...]
    final_state: dict
    command_log: tuple[CommandOutcome, ...]
    instrument: InstrumentKey
    warmup_start: datetime
    account_config_json: str
    strategy_spec: StrategySpec | None = None
    signal_timeframe: Timeframe | None = None

    @property
    def effective_signal_timeframe(self) -> Timeframe:
        return self.signal_timeframe or self.base_timeframe

    @property
    def run_id(self) -> str | None:
        # Without a declared implementation identity, the input ID cannot identify a run.
        if self.strategy_spec is None:
            return None
        payload = [self.input_id, self.execution_version, self.effective_signal_timeframe.value,
                   self.strategy_spec.model_dump()]
        encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), allow_nan=False)
        return sha256(encoded.encode()).hexdigest()


def _context(account: TradingEngine, candle: Candle, index: int, point: EquityPoint) -> BarContext:
    positions = tuple(PositionView(
        p.order_id, p.side, p.entry, p.quantity, p.margin, p.leverage,
        p.stop_loss, p.take_profit, p.trailing_stop, p.order_id in account.close_requests
    ) for p in account.positions.values())
    orders = tuple(OrderView(
        o.id, o.request.side, o.request.kind, o.request.margin, o.request.leverage,
        o.request.price, o.created_at
    ) for o in account.pending_orders())
    return BarContext(index, candle, point.equity, point.balance, account.cash,
                      account.available(), account.mark_price, positions, orders)


def _apply(account: TradingEngine, command: Command, now: datetime, index: int) -> CommandOutcome:
    target = None
    action = type(command).__name__
    if not isinstance(command, FrozenModel):
        raise TypeError("Unsupported strategy command: " + action)
    parameters_json = json.dumps(command.model_dump(mode="json"), sort_keys=True,
                                 separators=(",", ":"), allow_nan=False)
    try:
        if isinstance(command, Submit):
            # The strategy may retain and mutate its request; the account owns a detached copy.
            request = OrderRequest.model_validate(command.request.model_dump())
            target = account.submit(request, now).id
        elif isinstance(command, Cancel):
            target = command.order_id
            account.cancel(target)
        elif isinstance(command, Amend):
            target = command.order_id
            account.amend_order(target, command.price, now)
        elif isinstance(command, Close):
            target = command.position_id
            account.request_close(now, target, command.fraction)
        elif isinstance(command, SetProtection):
            target = command.position_id
            account.schedule_protection(target, command.stop_loss, command.take_profit,
                                        command.sl_mode, command.tp_mode, now)
        elif isinstance(command, SetTrailing):
            target = command.position_id
            account.set_trailing(target, command.percent)
        elif isinstance(command, SetBreakeven):
            target = command.position_id
            account.set_breakeven(target)
        else:
            raise TypeError("Unsupported strategy command: " + action)
    except ValueError as exc:
        # Business-rule rejections do not abort the run. Programming errors do.
        return CommandOutcome(now, index, action, target, False, str(exc), parameters_json)
    return CommandOutcome(now, index, action, target, True, parameters_json=parameters_json)


class StrategyExecution:
    """Trusted, incremental closed-bar execution shared by Backtest and Replay.

    Owns the strategy, virtual account and journals. The caller supplies only
    a validated warmup prefix and then one closed base candle at a time.
    No clock, history provider, HTTP, untrusted code or future tape is passed
    to the strategy. A failed execution cannot resume from partially mutated
    state; callers must discard it.
    """

    def __init__(self, instrument: InstrumentKey, config: AccountConfig,
                 start: datetime, warmup: Iterable[Candle],
                 strategy_factory: Callable[[], ClosedBarStrategy], *,
                 risk_inputs=None, cancelled: Callable[[], bool] | None = None):
        if start.utcoffset() is None or start.microsecond or start.second % instrument.base_seconds:
            raise ValueError("Strategy start must align to the base timeframe")
        validate_account_settings(instrument, config)
        if config.historical_risk and risk_inputs is None:
            raise ValueError("Historical risk requires fixed Mark Price and funding inputs")
        self.instrument = instrument
        self.start = start
        self.processed_bars = 0
        self.warmup_bars = 0
        self.observed_through = start
        self.failed = False
        self.command_log: list[CommandOutcome] = []
        with localcontext(Context(prec=28, rounding=ROUND_HALF_EVEN)):
            with localcontext():
                self._strategy = strategy_factory()
            mark = None
            previous = None
            for candle in warmup:
                if cancelled is not None and cancelled():
                    raise BacktestCancelled()
                self._validate_bar(candle)
                if candle.close_time > start or (previous is not None and candle.open_time < previous):
                    raise ValueError("Invalid strategy warmup history")
                with localcontext():
                    if self._strategy.on_warmup(candle) is not None:
                        raise ValueError("Warmup must not return trading commands")
                mark = D(str(candle.close))
                previous = candle.close_time
                self.warmup_bars += 1
            sequence = count(1)
            # Detach scenario settings and keep identifiers deterministic for
            # chart-independent parity. Manual Replay keeps its own UUIDs.
            owned_config = AccountConfig.model_validate(config.model_dump())
            self.account = create_trading_engine(instrument.market, owned_config, start, mark,
                                                order_id_factory=lambda: f"{next(sequence):032x}")
            if owned_config.historical_risk:
                marks, funding = risk_inputs
                self.account.risk_marks = dict(marks)
                self.account.risk_funding = dict(funding)
            self.equity_history = [equity_point(self.account, start)]

    def _validate_bar(self, candle: Candle):
        if (candle.close_time-candle.open_time != timedelta(seconds=self.instrument.base_seconds)
                or candle.open_time.microsecond or candle.open_time.second % self.instrument.base_seconds
                or min(candle.open, candle.high, candle.low, candle.close) <= 0):
            raise ValueError("Invalid strategy base candle")

    def advance(self, candle: Candle):
        """Apply fills/protection first, then sample equity, then issue commands.

        All new commands see the same closed-bar context; orders cannot fill on
        the candle that generated them. Gaps do not generate synthetic signals.
        """
        if self.failed:
            raise RuntimeError("Strategy execution failed; reset required")
        self._validate_bar(candle)
        if candle.open_time < self.observed_through:
            raise ValueError("Strategy candle already processed or out of order")
        index = self.processed_bars
        try:
            with localcontext(Context(prec=28, rounding=ROUND_HALF_EVEN)):
                self.account.on_candle(candle)
                point = equity_point(self.account, candle.close_time)
                self.equity_history.append(point)
                context = _context(self.account, candle, index, point)
                with localcontext():
                    commands = tuple(self._strategy.on_bar(context) or ())
                for command in commands:
                    self.command_log.append(_apply(self.account, command, candle.close_time, index))
        except Exception:
            self.failed = True
            raise
        self.observed_through = candle.close_time
        self.processed_bars += 1


def run_backtest(inputs: BacktestInput, strategy_factory: Callable[[], ClosedBarStrategy],
                 *, strategy_spec: StrategySpec | None = None,
                 signal_timeframe: Timeframe | None = None,
                 cancelled: Callable[[], bool] | None = None,
                 progress: Callable[[int], None] | None = None) -> BacktestRun:
    """Process closed base candles once, without timers, HTTP, or market-data requests.

    A factory must return a fresh deterministic strategy each run. Signals are
    generated only after trade processing at the close of each observed bar.
    Positions and pending orders are not forcibly closed at the end.
    """
    dataset = inputs.dataset
    signal_timeframe = Timeframe(signal_timeframe or dataset.instrument.base_timeframe)
    if signal_timeframe == Timeframe.S30 and dataset.instrument.base_timeframe != Timeframe.S30:
        raise ValueError("Signal timeframe cannot be smaller than base timeframe")
    config = inputs.account_config()
    execution = StrategyExecution(dataset.instrument, config, dataset.start,
                                  dataset.warmup_candles(), strategy_factory,
                                  risk_inputs=dataset.risk_inputs() if config.historical_risk else None,
                                  cancelled=cancelled)
    for candle in dataset.trading_candles():
        if cancelled is not None and cancelled():
            raise BacktestCancelled()
        execution.advance(candle)
        if progress is not None and execution.processed_bars % 256 == 0:
            progress(execution.processed_bars)
    if cancelled is not None and cancelled():
        raise BacktestCancelled()
    if progress is not None:
        progress(execution.processed_bars)
    dataset_id, input_id = inputs.identities()
    account = execution.account
    with localcontext(Context(prec=28, rounding=ROUND_HALF_EVEN)):
        return BacktestRun(
            dataset_id, input_id, EXECUTION_VERSION, dataset.instrument.base_timeframe,
            dataset.start, dataset.end, execution.observed_through, execution.warmup_bars, execution.processed_bars,
            tuple(execution.equity_history), tuple({**asdict(o), "request": o.request.model_dump()} for o in account.orders),
            tuple(dict(t) for t in account.trades), account.snapshot(), tuple(execution.command_log),
            dataset.instrument, dataset.warmup_start, inputs.account_config_json, strategy_spec, signal_timeframe,
        )
