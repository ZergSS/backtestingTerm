"""Saved revision attachment. User Python runs only in the isolated worker."""
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Literal

from pydantic import Field

from app.backtest.data import FrozenModel, InstrumentKey, validate_account_settings
from app.models.market import Timeframe
from app.strategies.models import PythonDraft, VisualDraft
from app.strategies.sdk import StrategyEnvironment
from app.strategies.visual import VisualStrategy, validate_visual_account
from app.trading import AccountConfig
from app.replay.python_runtime import ReplayPythonRuntime
from app.replay.diagnostics import ReplayDiagnostics

if TYPE_CHECKING:
    from app.replay.engine import ReplayEngine


class AttachStrategy(FrozenModel):
    strategy_id: str = Field(pattern=r"^[a-f0-9]{32}$")
    revision: int = Field(ge=1, strict=True)
    # The current Replay API loads a two-day base-candle warmup prefix.
    warmup_days: int = Field(default=2, ge=0, le=2, strict=True)
    config: AccountConfig


class ReplayStrategyInfo(FrozenModel):
    strategy_id: str
    revision: int
    name: str
    kind: Literal["visual", "python"] = "visual"
    image_id: str | None = None
    signal_timeframe: Timeframe
    require_full_coverage: bool
    warmup_start: datetime
    warmup_bars: int


def attach_visual(engine: "ReplayEngine", body: AttachStrategy, draft: VisualDraft):
    """Attach the exact validated revision to a fresh session; no provider calls."""
    spec = engine.stream_spec
    instrument = InstrumentKey(exchange=spec.exchange, market=spec.market, symbol=spec.symbol,
                               base_timeframe=Timeframe.S30 if engine.base_seconds == 30 else Timeframe.M1)
    definition = draft.definition
    config = body.config
    validate_account_settings(instrument, config)
    validate_visual_account(definition, instrument.market, config)
    if config.historical_risk:
        raise ValueError("Historical risk is not supported for strategy Replay yet")
    start = engine.clock.start
    warmup = start - timedelta(days=body.warmup_days)
    env = StrategyEnvironment(instrument, definition.signal_timeframe, start,
                              definition.require_full_coverage)
    diagnostics = ReplayDiagnostics(engine.base_seconds, definition.indicators)
    engine.initialize_strategy(instrument, config,
                               lambda: VisualStrategy(env, definition, observer=diagnostics.observe_visual),
                               warmup_start=warmup)
    engine.diagnostics = diagnostics
    engine.strategy_attachment = ReplayStrategyInfo(
        strategy_id=body.strategy_id, revision=body.revision, name=definition.name,
        signal_timeframe=definition.signal_timeframe,
        require_full_coverage=definition.require_full_coverage,
        warmup_start=warmup, warmup_bars=engine.strategy_execution.warmup_bars,
    )
    engine.strategy_attach_request = body.model_copy(deep=True)

def attach_python(engine: "ReplayEngine", body: AttachStrategy, draft: PythonDraft,
                  runtime: ReplayPythonRuntime):
    """Only trusted host adapter runs in API; user source stays in Docker."""
    spec = engine.stream_spec
    instrument = InstrumentKey(exchange=spec.exchange, market=spec.market, symbol=spec.symbol,
                               base_timeframe=Timeframe.S30 if engine.base_seconds == 30 else Timeframe.M1)
    validate_account_settings(instrument, body.config)
    if body.config.historical_risk:
        raise ValueError("Historical risk is not supported for strategy Replay yet")
    if draft.engine != "sdk":
        raise ValueError("Replay supports Python SDK strategies only")
    start = engine.clock.start
    warmup = start - timedelta(days=body.warmup_days)
    env = StrategyEnvironment(instrument, draft.signal_timeframe, start, draft.require_full_coverage)
    engine.initialize_strategy(instrument, body.config, lambda: runtime.open(env), warmup_start=warmup)
    engine.diagnostics = ReplayDiagnostics(engine.base_seconds)
    engine.strategy_attachment = ReplayStrategyInfo(
        strategy_id=body.strategy_id, revision=body.revision, name=draft.name, kind="python",
        image_id=runtime.sandbox.image_id, signal_timeframe=draft.signal_timeframe,
        require_full_coverage=draft.require_full_coverage,
        warmup_start=warmup, warmup_bars=engine.strategy_execution.warmup_bars,
    )
    engine.strategy_attach_request = body.model_copy(deep=True)
