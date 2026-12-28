"""Offline execution of trusted, deterministic closed-base-bar strategies.

This is an internal Core interface, not a sandbox or user-code execution service.
The callback gets only the current closed candle and a read-only account view.
"""
from collections.abc import Callable, Iterable
from dataclasses import asdict, dataclass
from datetime import datetime
from decimal import Context, Decimal as D, ROUND_HALF_EVEN, localcontext
from itertools import count
from hashlib import sha256
import json
from typing import Protocol

from pydantic import Field

from app.backtest.data import BacktestInput, FrozenModel, InstrumentKey, StrategySpec
from app.execution import create_trading_engine, equity_point
from app.models.market import Candle, Timeframe
from app.statistics import EquityPoint
from app.trading import OrderRequest, ProtectionMode, TradingEngine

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
    # Match the default Decimal precision of Replay, independent of caller context.
    with localcontext(Context(prec=28, rounding=ROUND_HALF_EVEN)):
        with localcontext():
            strategy = strategy_factory()
        warmup_bars = 0
        mark = None
        for candle in dataset.warmup_candles():
            if cancelled is not None and cancelled():
                raise BacktestCancelled()
            with localcontext():
                if strategy.on_warmup(candle) is not None:
                    raise ValueError("Warmup must not return trading commands")
            mark = D(str(candle.close))
            warmup_bars += 1

        # IDs are deterministic within a run; Replay still uses random UUIDs.
        sequence = count(1)
        account = create_trading_engine(dataset.instrument.market, inputs.account_config(),
                                        dataset.start, mark,
                                        order_id_factory=lambda: f"{next(sequence):032x}")
        if account.config.historical_risk:
            account.risk_marks, account.risk_funding = dataset.risk_inputs()

        equity = [equity_point(account, dataset.start)]
        outcomes = []
        processed_bars = 0
        for index, candle in enumerate(dataset.trading_candles()):
            if cancelled is not None and cancelled():
                raise BacktestCancelled()
            account.on_candle(candle)
            point = equity_point(account, candle.close_time)
            equity.append(point)
            context = _context(account, candle, index, point)
            # Materialize before execution so all commands see the same closed-bar context.
            # Do not let a strategy's changes to Decimal context alter account arithmetic.
            with localcontext():
                commands = tuple(strategy.on_bar(context) or ())
            for command in commands:
                outcomes.append(_apply(account, command, candle.close_time, index))
            processed_bars += 1
            if progress is not None and processed_bars % 256 == 0:
                progress(processed_bars)

        if cancelled is not None and cancelled():
            raise BacktestCancelled()
        if progress is not None:
            progress(processed_bars)
        dataset_id, input_id = inputs.identities()
        return BacktestRun(
            dataset_id, input_id, EXECUTION_VERSION, dataset.instrument.base_timeframe,
            dataset.start, dataset.end, equity[-1].time, warmup_bars, processed_bars,
            tuple(equity), tuple({**asdict(o), "request": o.request.model_dump()} for o in account.orders),
            tuple(dict(t) for t in account.trades), account.snapshot(), tuple(outcomes),
            dataset.instrument, dataset.warmup_start, inputs.account_config_json, strategy_spec, signal_timeframe,
        )
