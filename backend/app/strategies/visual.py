"""Validated, declarative visual strategy rules. No arbitrary Python evaluation."""
from dataclasses import dataclass
from decimal import Decimal
from typing import Annotated, Literal

from pydantic import Field, model_validator

from app.backtest.data import BacktestInput, FrozenModel, StrategySpec
from app.models.market import Candle, Exchange, Timeframe
from app.strategies.sdk import Close, OrderRequest, SignalContext, SignalStrategy, Submit, run_strategy
from app.technical.api import IndicatorSpec, indicator_state
from app.technical.timeframes import ClosedTimeframeBar

VISUAL_VERSION = "1"


class PriceOperand(FrozenModel):
    kind: Literal["price"]
    field: Literal["open","high","low","close","volume"]


class ConstantOperand(FrozenModel):
    kind: Literal["constant"]
    value: float


class IndicatorOperand(FrozenModel):
    kind: Literal["indicator"]
    indicator_id: str = Field(min_length=1,max_length=64)
    line: str = Field(default="value",min_length=1,max_length=64)


Operand = Annotated[PriceOperand | ConstantOperand | IndicatorOperand,Field(discriminator="kind")]


class Condition(FrozenModel):
    left: Operand
    operator: Literal["gt","gte","lt","lte","cross_above","cross_below"]
    right: Operand


class RuleGroup(FrozenModel):
    match: Literal["all","any"] = "all"
    conditions: tuple[Condition,...] = Field(min_length=1,max_length=20)


class Risk(FrozenModel):
    margin: Decimal = Field(gt=0,le=1_000_000_000)
    leverage: int = Field(default=1,ge=1,le=100,strict=True)
    stop_loss_pct: Decimal | None = Field(default=None,gt=0,lt=100)
    take_profit_pct: Decimal | None = Field(default=None,gt=0,le=1000)


class VisualStrategyDefinition(FrozenModel):
    name: str = Field(min_length=1,max_length=100)
    description: str = Field(default="",max_length=2000)
    signal_timeframe: Timeframe = Timeframe.M5
    require_full_coverage: bool = False
    indicators: tuple[IndicatorSpec,...] = Field(default=(),max_length=14)
    long_entry: RuleGroup | None = None
    short_entry: RuleGroup | None = None
    long_exit: RuleGroup | None = None
    short_exit: RuleGroup | None = None
    risk: Risk

    @model_validator(mode="after")
    def check_rules(self):
        if self.long_entry is None and self.short_entry is None:
            raise ValueError("At least one entry rule is required")
        if self.long_entry is None and self.long_exit is not None:
            raise ValueError("Long exit requires a long entry")
        if self.short_entry is None and self.short_exit is not None:
            raise ValueError("Short exit requires a short entry")
        if self.short_entry is not None and self.risk.take_profit_pct is not None and self.risk.take_profit_pct >= 100:
            raise ValueError("Short take profit percent must be below 100")
        ids: dict[str,tuple[str,...]] = {}
        for spec in self.indicators:
            if spec.id in ids:
                raise ValueError("Duplicate indicator id")
            ids[spec.id] = indicator_state(spec,Exchange.BYBIT)[0]
        for group in (self.long_entry,self.short_entry,self.long_exit,self.short_exit):
            if group:
                for condition in group.conditions:
                    for operand in (condition.left,condition.right):
                        if isinstance(operand,IndicatorOperand) and operand.line not in ids.get(operand.indicator_id,()):
                            raise ValueError("Unknown indicator reference or line")
        return self


@dataclass(frozen=True,slots=True)
class _Snapshot:
    candle: Candle
    values: dict[str,dict[str,float | None]]

    def value(self, operand: Operand) -> float | None:
        if isinstance(operand,ConstantOperand):
            return operand.value
        if isinstance(operand,PriceOperand):
            return getattr(self.candle,operand.field)
        return self.values[operand.indicator_id][operand.line]


def _matches(condition: Condition, current: _Snapshot, previous: _Snapshot | None) -> bool:
    a,b = current.value(condition.left),current.value(condition.right)
    if a is None or b is None:
        return False
    op = condition.operator
    if op == "gt": return a>b
    if op == "gte": return a>=b
    if op == "lt": return a<b
    if op == "lte": return a<=b
    if previous is None:
        return False
    x,y = previous.value(condition.left),previous.value(condition.right)
    if x is None or y is None:
        return False
    return x<=y and a>b if op=="cross_above" else x>=y and a<b


def _group(rule: RuleGroup | None, current: _Snapshot, previous: _Snapshot | None) -> bool:
    if rule is None:
        return False
    values = (_matches(condition,current,previous) for condition in rule.conditions)
    return all(values) if rule.match=="all" else any(values)


class VisualStrategy(SignalStrategy):
    """Single position, market entries, explicit exit rules, no same-bar reversal."""
    def __init__(self, environment, definition: VisualStrategyDefinition, *, observer=None):
        super().__init__(environment)
        self.definition = definition
        self._observer = observer
        self._indicators = {spec.id: indicator_state(spec,environment.instrument.exchange)
                            for spec in definition.indicators}
        self._previous: _Snapshot | None = None

    def _update(self, bar: ClosedTimeframeBar):
        current = _Snapshot(bar.candle,{key:dict(zip(names,update(bar.candle),strict=True))
                                       for key,(names,update) in self._indicators.items()})
        previous,self._previous = self._previous,current
        return current,previous

    def on_signal_warmup(self, bar: ClosedTimeframeBar):
        self._update(bar)

    def on_signal(self, context: SignalContext):
        current,previous = self._update(context.bar)
        if self._observer is not None:
            self._observer(context, current.values)
        cfg,account = self.definition,context.account
        if account.positions:
            return [Close(position_id=p.id) for p in account.positions
                    if not p.close_pending and _group(cfg.long_exit if p.side=="long" else cfg.short_exit,current,previous)]
        if account.pending_orders:
            return None
        long = _group(cfg.long_entry,current,previous)
        short = _group(cfg.short_entry,current,previous)
        # Simultaneous opposed entries are ambiguous; never silently choose one.
        if long==short:
            return None
        risk=cfg.risk
        return [Submit(request=OrderRequest(
            side="long" if long else "short",margin=risk.margin,leverage=risk.leverage,
            stop_loss=risk.stop_loss_pct,take_profit=risk.take_profit_pct,
            sl_mode="price_pct",tp_mode="price_pct",
        ))]


def validate_visual_account(definition: VisualStrategyDefinition, market: str, config):
    """Shared market and leverage restrictions for Backtest and Replay."""
    if market=="spot" and (definition.short_entry is not None or definition.risk.leverage!=1):
        raise ValueError("Spot visual strategies support long entries with leverage 1 only")
    if market=="futures" and definition.risk.leverage!=1:
        raise ValueError("MOEX futures use contract guarantee margin, not leverage")
    if definition.risk.leverage>config.max_leverage:
        raise ValueError("Strategy leverage exceeds account limit")


def run_visual(inputs: BacktestInput, definition: VisualStrategyDefinition, *, cancelled=None, progress=None):
    # Detach editable input and validate again before constructing fresh state.
    definition = VisualStrategyDefinition.model_validate_json(definition.model_dump_json())
    validate_visual_account(definition, inputs.dataset.instrument.market, inputs.account_config())
    identity=StrategySpec.from_parameters("visual-rules",VISUAL_VERSION,definition.model_dump(mode="json"))
    return run_strategy(inputs,lambda environment:VisualStrategy(environment,definition),
                        signal_timeframe=definition.signal_timeframe,
                        require_full_coverage=definition.require_full_coverage,strategy_spec=identity,
                        cancelled=cancelled,progress=progress)

