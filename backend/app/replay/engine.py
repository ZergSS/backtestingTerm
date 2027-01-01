"""In-memory replay core. Input is a fixed, validated minute history."""
from dataclasses import dataclass
from datetime import datetime, timedelta
from collections.abc import Callable, Iterable

from app.backtest.data import InstrumentKey, normalize_period
from app.backtest.runner import ClosedBarStrategy, StrategyExecution
from app.models.market import Candle, Exchange, Timeframe
from app.trading import TradingEngine, AccountConfig
from app.statistics import EquityPoint
from app.execution import create_trading_engine, equity_point
from decimal import Decimal
from app.replay.aggregator import ReplayBar, TimeframeAggregator, bucket_bounds
from app.replay.clock import ClockSnapshot, ClockState, VirtualClock, utc
from app.replay.history import ReplayHistory
from app.replay.strategy import AttachStrategy, ReplayStrategyInfo
from app.replay.python_runtime import ReplayPythonRuntime
from app.replay.diagnostics import ReplayDiagnostics
from app.strategies.isolated.protocol import SandboxError
from time import monotonic


@dataclass(frozen=True, slots=True)
class ReplaySnapshot:
    clock: ClockSnapshot
    timeframe: Timeframe
    bars: tuple[ReplayBar, ...]
    processed_minutes: int
    buffered_until: datetime | None = None
    skip_gaps: bool = False
    skipped_seconds: float = 0.0
    revision: int = 0
    waiting_for_candle: bool = False
    buffer_loading: bool = False
    buffer_stalled: bool = False
    buffer_error: str | None = None
    strategy_active: bool = False
    strategy_processed_bars: int = 0
    strategy_error: str | None = None
    strategy_attachment: ReplayStrategyInfo | None = None


class ReplayEngine:
    """Single-owner engine; never publishes minutes before their close time.

    The caller supplies warmup history before clock.start when desired.
    Missing minutes are not manufactured. Streaming and session persistence
    are separate integration layers.
    """

    def __init__(self, clock: VirtualClock, exchange: Exchange,
                 timeframe: Timeframe, minutes: Iterable[Candle], base_seconds: int = 60,
                 *, snapshot_limit: int | None = None):
        self.trading: TradingEngine | None = None
        self.strategy_execution: StrategyExecution | None = None
        self.strategy_error: str | None = None
        self.strategy_attachment: ReplayStrategyInfo | None = None
        self.strategy_attach_request: AttachStrategy | None = None
        self.remote_runtime: ReplayPythonRuntime | None = None
        self.diagnostics: ReplayDiagnostics | None = None
        self.trade_cursor = 0
        self.equity_history: list[EquityPoint] = []
        self.base_seconds = base_seconds
        self.revision = 0
        self.snapshot_limit = snapshot_limit
        self.skip_gaps = False
        self.skipped_seconds = 0.0
        if timeframe == Timeframe.S30 and base_seconds != 30:
            raise ValueError("30s requires a session started in 30s mode")
        self.clock = clock
        self.exchange = exchange
        self.timeframe = timeframe
        rows = sorted(minutes, key=lambda row: row.open_time)
        self._minutes = ReplayHistory(base_seconds)
        previous = None
        for row in rows:
            if (row.close_time - row.open_time != timedelta(seconds=self.base_seconds)
                    or utc(row.open_time).second % self.base_seconds or row.open_time.microsecond):
                raise ValueError("Expected aligned base candle history")
            if previous is not None and row.open_time < previous:
                raise ValueError("Duplicate or overlapping minute history")
            previous = row.close_time
        self._minutes.append_validated(rows)
        self._cursor = 0
        self._chart_context: dict[Timeframe, tuple[ReplayBar, ...]] = {}
        self.buffered_until = clock.end
        self.buffer_task = None
        self.buffer_error = None
        self.buffer_retry_at = 0.0
        self._aggregator = TimeframeAggregator(exchange, timeframe, self.base_seconds, snapshot_limit)

    def initialize_buffer(self, until: datetime):
        self.clock.initialize_limit(until)
        self.buffered_until = until

    def append_history(self, rows: Iterable[Candle], until: datetime):
        if not self.buffered_until < until <= self.clock.end:
            raise ValueError("Invalid history coverage")
        rows = tuple(sorted(rows, key=lambda row: row.open_time))
        previous = self.buffered_until
        for row in rows:
            if (row.open_time < previous or row.close_time > until
                    or row.close_time - row.open_time != timedelta(seconds=self.base_seconds)
                    or utc(row.open_time).second % self.base_seconds or row.open_time.microsecond):
                raise ValueError("Invalid appended minute history")
            previous = row.close_time
        self._minutes.append_validated(rows)
        self.clock.set_limit(until)
        self.buffered_until = until

    def prestart_rows(self):
        return tuple(self._minutes[i] for i in range(self._minutes.index_at(self.clock.start)))

    def has_chart_context(self, timeframe: Timeframe):
        return timeframe in self._chart_context

    def install_chart_context(self, timeframe: Timeframe, bars: tuple[ReplayBar, ...]):
        # Validate before saving; do not modify trading, the base tape or clock.
        validator=TimeframeAggregator(self.exchange,timeframe,self.base_seconds,self.snapshot_limit)
        validator.seed(bars,self.clock.start)
        self._chart_context[timeframe]=bars
        if timeframe==self.timeframe:
            self._reset()

    def _reset(self):
        self.revision += 1
        self._cursor = 0
        self._aggregator = TimeframeAggregator(self.exchange, self.timeframe, self.base_seconds, self.snapshot_limit)
        if self.timeframe in self._chart_context:
            self._aggregator.seed(self._chart_context[self.timeframe],self.clock.start)
            self._cursor=self._minutes.index_at(self.clock.start)

    def abort_remote(self):
        if self.remote_runtime is not None:
            self.remote_runtime.abort()

    def _remote_failure(self, error, position):
        self.abort_remote()
        self.remote_runtime = None
        detail = " " + str(error)[:300] if isinstance(error, SandboxError) else ""
        self.strategy_error = "Python strategy failed; reset account required." + detail
        return self.clock.reanchor(position, ClockState.PAUSED)

    def _sync(self, clock: ClockSnapshot, *, bounded=True) -> ReplaySnapshot:
        target = self._minutes.index_at(clock.current)
        remote = self.remote_runtime
        if remote is not None:
            try:
                remote.check()
            except Exception as exc:
                position = max(clock.start, self._minutes[self.trade_cursor-1].close_time) if self.trade_cursor else clock.start
                clock = self._remote_failure(exc, position)
                target = self.trade_cursor
                remote = None
        # The clock advances at the strategy's sustainable rate, not faster
        # than the trusted account can process. Bound polling work even if an
        # inactive browser resumes at high speed.
        if remote is not None and bounded and target > self.trade_cursor + 120:
            target = self.trade_cursor + 120
            state = ClockState.PLAYING if clock.state == ClockState.FINISHED else clock.state
            clock = self.clock.reanchor(self._minutes[target-1].close_time, state)
        started = monotonic()
        if self.trading is not None:
            while self.trade_cursor < target:
                candle = self._minutes[self.trade_cursor]
                if self.strategy_execution is None:
                    self.trading.on_candle(candle)
                    self.record_equity(candle.close_time)
                else:
                    pending = self.trading.pending_orders() if self.diagnostics is not None else ()
                    try:
                        try:
                            self.strategy_execution.advance(candle)
                        finally:
                            if self.diagnostics is not None:
                                self.diagnostics.capture(self.strategy_execution, candle, pending)
                    except Exception as exc:
                        # The account and strategy may already have mutated.
                        # Do not retry the same candle or continue with future
                        # bars. Keep the failed session observable until reset.
                        self.trade_cursor += 1
                        if remote is not None:
                            clock = self._remote_failure(exc, candle.close_time)
                            remote = None
                        else:
                            self.strategy_error = "Strategy execution failed; reset account required"
                            clock = self.clock.seek(candle.close_time)
                        if self.diagnostics is not None:
                            self.diagnostics.events.append(time=candle.close_time, bar_open=candle.open_time,
                                kind="error", action="Execution", reason=self.strategy_error)
                        target = self.trade_cursor
                        break
                self.trade_cursor += 1
                if remote is not None and bounded and self.trade_cursor < target and monotonic()-started >= .5:
                    target = self.trade_cursor
                    state = ClockState.PLAYING if clock.state == ClockState.FINISHED else clock.state
                    clock = self.clock.reanchor(candle.close_time, state)
                    break
        if remote is not None:
            if clock.state == ClockState.FINISHED:
                try:
                    remote.finish()
                except Exception as exc:
                    clock = self._remote_failure(exc, clock.current)
                finally:
                    self.remote_runtime = None
            elif clock.state == ClockState.PLAYING:
                clock = self.clock.reanchor(clock.current, clock.state)
        if target < self._cursor:
            self._reset()
        if self.snapshot_limit is not None and self.timeframe == (Timeframe.S30 if self.base_seconds == 30 else Timeframe.M1):
            self._cursor = max(self._cursor, target-self.snapshot_limit)
        while self._cursor < target:
            row = self._minutes[self._cursor]
            self._aggregator.ingest(row, row.close_time)
            self._cursor += 1
        # Distinguish a verified gap from waiting for the next history page.
        # Never publish the next future candle or fabricate candles in gaps.
        stalled = clock.current >= self.buffered_until and clock.current < clock.end
        last_close = self._minutes[target-1].close_time if target else clock.start
        waiting = not stalled and clock.current-max(last_close,clock.start)>=timedelta(minutes=5)
        return ReplaySnapshot(clock, self.timeframe,
                              self._aggregator.snapshot(clock.current, self.snapshot_limit), self._cursor,
                              self.buffered_until, self.skip_gaps, self.skipped_seconds, self.revision,
                              waiting, self.buffer_task is not None and not self.buffer_task.done(),
                              stalled, self.buffer_error,
                              self.strategy_execution is not None,
                              self.strategy_execution.processed_bars if self.strategy_execution else 0,
                              self.strategy_error, self.strategy_attachment)

    def snapshot(self) -> ReplaySnapshot:
        state = self.clock.snapshot()
        if self.skip_gaps and state.state == ClockState.PLAYING:
            index = self._minutes.index_at(state.current)
            target = (self._minutes[index].open_time if index < len(self._minutes)
                      else self.buffered_until)
            if (self.remote_runtime is None or index == self.trade_cursor) and target - state.current >= timedelta(minutes=5):
                advanced = self.clock.jump_gap(target, state.current)
                if advanced.current == target:
                    self.skipped_seconds += (target - state.current).total_seconds()
                state = advanced
        return self._sync(state)

    def set_skip_gaps(self, enabled: bool) -> ReplaySnapshot:
        self.skip_gaps = enabled
        return self.snapshot()

    def _require_strategy_ready(self):
        if self.strategy_error is not None:
            raise ValueError(self.strategy_error)

    def play(self) -> ReplaySnapshot:
        self._require_strategy_ready()
        self.clock.play()
        return self.snapshot()

    def pause(self) -> ReplaySnapshot:
        state = self.clock.pause()
        if self.remote_runtime is not None and state.state == ClockState.FINISHED and self._minutes.index_at(state.current) > self.trade_cursor:
            state = self.clock.reanchor(state.current, ClockState.PAUSED)
        return self._sync(state)

    def stop(self) -> ReplaySnapshot:
        if self.trading is not None:
            raise ValueError("Reset trading account before restarting replay")
        self.skipped_seconds = 0.0
        return self._sync(self.clock.stop())

    def seek(self, position: datetime) -> ReplaySnapshot:
        self._require_strategy_ready()
        if self.trading is not None and position < self.clock.snapshot().current:
            raise ValueError("Backward seek disabled while trading account is active")
        if self.remote_runtime is not None and self._minutes.index_at(position)-self.trade_cursor > 2880:
            raise ValueError("Python Replay step/seek exceeds 2880 base candles; use Play or a smaller timeframe")
        return self._sync(self.clock.seek(position), bounded=False)

    def record_equity(self, time):
        account = self.trading
        if account is None:
            return
        self.equity_history.append(equity_point(account, time))

    def initialize_trading(self, config: AccountConfig):
        if self.strategy_execution is not None:
            raise ValueError("Reset strategy account before manual trading")
        state = self.snapshot()
        self.trade_cursor = self._minutes.index_at(state.clock.current)
        mark = Decimal(str(self._minutes[self.trade_cursor - 1].close)) if self.trade_cursor else None
        market = getattr(getattr(self, 'stream_spec', None), 'market', None)
        self.trading = create_trading_engine(market, config, state.clock.current, mark)
        self.equity_history = []
        self.record_equity(state.clock.current)
        return self.trading.snapshot()

    def initialize_strategy(self, instrument: InstrumentKey, config: AccountConfig,
                            strategy_factory: Callable[[], ClosedBarStrategy], *,
                            warmup_start: datetime | None = None):
        """Internal trusted attachment, not an HTTP or user-code interface.

        Only attach at the start of a fresh/pause-reset session. Strategy
        warmup uses the base tape, never chart context or buffered future rows.
        Historical-risk data provisioning for strategy sessions is deferred.
        """
        state = self.clock.snapshot()
        if self.trading is not None or self.strategy_execution is not None:
            raise ValueError("Reset existing trading account first")
        if state.current != state.start or state.state not in (ClockState.PAUSED, ClockState.STOPPED):
            raise ValueError("Attach strategy before starting replay")
        if instrument.exchange != self.exchange or instrument.base_seconds != self.base_seconds:
            raise ValueError("Strategy instrument does not match replay base tape")
        spec = getattr(self, "stream_spec", None)
        if spec is not None and (instrument.market != spec.market or instrument.symbol != spec.symbol.upper()):
            raise ValueError("Strategy instrument does not match replay instrument")
        if config.historical_risk:
            raise ValueError("Historical risk is not supported for strategy Replay yet")
        first = self._minutes[0].open_time if len(self._minutes) else state.start
        begin = warmup_start if warmup_start is not None else getattr(self, "warmup_start", min(first, state.start))
        begin, _, _ = normalize_period(instrument, begin, state.start, state.end)
        if hasattr(self, "warmup_start") and begin < self.warmup_start:
            raise ValueError("Strategy warmup precedes available base history")
        cursor = self._minutes.index_at(state.start)
        execution = StrategyExecution(instrument, config, state.start,
                                      (self._minutes[i] for i in range(cursor)
                                       if self._minutes[i].open_time >= begin),
                                      strategy_factory)
        # Publish only after all warmup and validation completed successfully.
        self.strategy_execution = execution
        self.trading = execution.account
        self.equity_history = execution.equity_history
        self.trade_cursor = cursor
        self.strategy_error = None
        return self.trading.snapshot()

    def reset_trading(self):
        if self.remote_runtime is not None:
            # Discarded account: do not execute more signals during reset.
            self.clock.pause()
            runtime = self.remote_runtime
            try:
                runtime.finish()
            except Exception:
                runtime.abort()
            finally:
                self.remote_runtime = None
        else:
            self.pause()
        self.trading = None
        self.strategy_execution = None
        self.diagnostics = None
        self.strategy_error = None
        self.strategy_attachment = None
        self.strategy_attach_request = None
        self.trade_cursor = 0
        self.equity_history = []

    def step(self, delta: timedelta = timedelta(minutes=1)) -> ReplaySnapshot:
        self._require_strategy_ready()
        return self._sync(self.clock.step(delta))

    def step_bar(self) -> ReplaySnapshot:
        """Advance to the next close boundary, skipping buckets without data.

        A partial current bucket closes at its calendar boundary. When
        already between trading buckets, find the next observed minute.
        """
        self._require_strategy_ready()
        state = self.clock.snapshot()
        if state.state == ClockState.PLAYING:
            raise RuntimeError("Pause before stepping")
        if state.current >= state.end:
            return self._sync(state)
        start, finish = bucket_bounds(state.current, self.exchange, self.timeframe)
        index = self._minutes.index_at(state.current)
        # A bucket already containing known minutes still needs to close,
        # even if no additional trades occur before its boundary.
        self._sync(state)
        latest = self._aggregator.snapshot(state.current, 1)
        has_current = bool(latest and latest[-1].candle.open_time == start)
        if not has_current and index < len(self._minutes):
            row = self._minutes[index]
            _, finish = bucket_bounds(row.open_time, self.exchange, self.timeframe)
        elif not has_current:
            finish = state.end
        return self.seek(min(finish, self.buffered_until))

    def set_speed(self, speed: float) -> ReplaySnapshot:
        return self._sync(self.clock.set_speed(speed))

    def set_timeframe(self, timeframe: Timeframe) -> ReplaySnapshot:
        if timeframe == Timeframe.S30 and self.base_seconds != 30:
            raise ValueError("Restart replay in 30s mode to use archived trades")
        self.timeframe = timeframe
        self._reset()
        return self.snapshot()
