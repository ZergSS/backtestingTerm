"""Bounded in-sample optimization of declarative strategies over prepared history."""
from copy import deepcopy
from dataclasses import dataclass
from datetime import UTC, timedelta
from decimal import Context, Decimal, ROUND_HALF_EVEN, localcontext
from math import prod
from itertools import groupby
from random import Random
from typing import Annotated, Callable, Literal

from pydantic import AwareDatetime, Field, ValidationError, field_validator, model_validator

from app.backtest.data import BacktestInput, FrozenModel, HistoricalDataset, validate_account_settings
from app.backtest.runner import BacktestCancelled
from app.models.market import Exchange, Timeframe
from app.trading import AccountConfig
from app.statistics import report
from app.strategies.walk_forward_analytics import WalkForwardAnalytics
from app.strategies.visual import VisualStrategyDefinition, run_visual

MAX_TRIALS = 128
MAX_BAR_EVALUATIONS = 20_000_000
Number = Annotated[Decimal, Field(max_digits=30, decimal_places=12, allow_inf_nan=False)]
Objective = Literal["return_pct", "net_profit", "profit_factor", "sharpe_ratio", "max_drawdown_pct"]
RISK_FIELDS = {"margin", "leverage", "stop_loss_pct", "take_profit_pct"}
INDICATOR_FIELDS = {"period", "fast", "slow", "signal", "adx_period", "multiplier",
                    "tenkan", "kijun", "span_b", "displacement"}
INTEGER_FIELDS = (INDICATOR_FIELDS - {"multiplier"}) | {"leverage"}


# Stable numeric representation of fixed-duration signal frames. Monthly
# buckets are intentionally not encoded as a fixed number of minutes.
SIGNAL_FRAMES = {1:Timeframe.M1,5:Timeframe.M5,15:Timeframe.M15,30:Timeframe.M30,
                 60:Timeframe.H1,240:Timeframe.H4,1440:Timeframe.D1,10080:Timeframe.W1}
SCENARIO_FIELDS = {"signal_timeframe", "max_leverage", "fee_rate", "slippage_bps"}


def validate_scenario_axis(axis):
    if axis.indicator_id is not None or axis.field not in SCENARIO_FIELDS:
        raise ValueError("Unsupported scenario axis")
    if len(set(axis.values))!=len(axis.values):
        raise ValueError("Duplicate scenario value")
    for value in axis.values:
        if axis.field=="signal_timeframe" and value not in SIGNAL_FRAMES:
            raise ValueError("Signal timeframe requires supported whole minutes: 1, 5, 15, 30, 60, 240, 1440, 10080")
        if axis.field=="max_leverage" and (value!=value.to_integral_value() or not 1<=value<=100):
            raise ValueError("Account leverage limit requires integer 1..100")
        if axis.field=="fee_rate" and not 0<=value<=Decimal("0.01"):
            raise ValueError("Fee rate requires fraction 0..0.01")
        if axis.field=="slippage_bps" and not 0<=value<=100:
            raise ValueError("Slippage requires 0..100 bps")


def has_scenario_axes(spec):
    return any(axis.scope=="scenario" for axis in spec.axes)


def validate_scenario_plan(spec,instrument,config,*,native_engine=False):
    for axis in spec.axes:
        if axis.scope!="scenario" or axis.field=="signal_timeframe":
            continue
        if axis.field=="max_leverage" and instrument.market in ("spot","futures"):
            if any(value!=1 for value in axis.values):
                raise ValueError("Spot and MOEX futures require account leverage 1")
        if axis.field=="fee_rate" and (config.maker_fee is not None or config.taker_fee is not None):
            raise ValueError("Fee rate axis requires no separate maker/taker fees")
        if native_engine and axis.field in ("max_leverage","slippage_bps"):
            raise ValueError("Backtesting.py scenario only supports signal timeframe and fee axes")
        for value in axis.values:
            candidate=AccountConfig.model_validate({**config.model_dump(),axis.field:value})
            validate_account_settings(instrument,candidate)


def candidate_timeframe(timeframe,spec,index):
    for axis,value in zip(spec.axes,spec.values_at(index),strict=True):
        if axis.scope=="scenario" and axis.field=="signal_timeframe":
            return SIGNAL_FRAMES[int(value)]
    return timeframe


def candidate_config(config,spec,index):
    overrides={a.field:v for a,v in zip(spec.axes,spec.values_at(index),strict=True)
               if a.scope=="scenario" and a.field!="signal_timeframe"}
    return AccountConfig.model_validate({**config.model_dump(),**overrides}) if overrides else config


def candidate_inputs(inputs,spec,index):
    config=inputs.account_config()
    selected=candidate_config(config,spec,index)
    return inputs if selected==config else BacktestInput.from_config(inputs.dataset,selected)


class CandidateScenario(FrozenModel):
    # Full validated account settings, not just displayed overrides.
    input_id: str = Field(pattern=r"^[a-f0-9]{64}$")
    signal_timeframe: Timeframe
    config: AccountConfig


class ParameterAxis(FrozenModel):
    # None addresses risk; otherwise use the exact indicator ID (not a dotted path).
    scope: Literal["strategy","scenario"] = "strategy"
    indicator_id: str | None = Field(default=None, min_length=1, max_length=64)
    field: str = Field(min_length=1, max_length=32)
    values: tuple[Number, ...] = Field(min_length=1, max_length=64)

    @model_validator(mode="after")
    def check_axis(self):
        if self.scope=="scenario":
            validate_scenario_axis(self)
            return self
        allowed = RISK_FIELDS if self.indicator_id is None else INDICATOR_FIELDS
        if self.field not in allowed:
            raise ValueError("Unsupported optimization field")
        if len(set(self.values)) != len(self.values):
            raise ValueError("Duplicate parameter value")
        return self


MAX_WALK_FORWARD_WINDOWS = 16


@dataclass(frozen=True)
class WindowPeriod:
    index: int
    start: AwareDatetime
    split: AwareDatetime
    end: AwareDatetime


class WalkForwardSpec(FrozenModel):
    train_minutes: int = Field(ge=1,le=1_052_640,strict=True)
    test_minutes: int = Field(ge=1,le=1_052_640,strict=True)
    mode: Literal["rolling","expanding"] = "rolling"

    def periods(self,start,end):
        train=timedelta(minutes=self.train_minutes)
        test=timedelta(minutes=self.test_minutes)
        count=(end-start-train)//test
        if not 2<=count<=MAX_WALK_FORWARD_WINDOWS:
            raise ValueError("Walk-Forward requires 2 to 16 complete validation windows")
        return tuple(WindowPeriod(i,start+i*test if self.mode=="rolling" else start,
                                  start+train+i*test,start+train+(i+1)*test)
                     for i in range(count))


class TPEConfig(FrozenModel):
    # The proposal algorithm and package version are part of the frozen plan.
    version: Literal["4.6.0"] = "4.6.0"
    algorithm: Literal["1"] = "1"
    startup_trials: int = Field(default=10,ge=1,le=100,strict=True)


class OptimizationSpec(FrozenModel):
    method: Literal["grid", "random", "tpe"] = "grid"
    objective: Objective = "return_pct"
    axes: tuple[ParameterAxis, ...] = Field(min_length=1, max_length=8)
    max_trials: int = Field(default=MAX_TRIALS, ge=1, le=MAX_TRIALS, strict=True)
    seed: int = Field(default=0, ge=0, le=2**32-1, strict=True)
    min_trades: int = Field(default=1, ge=0, le=1_000_000, strict=True)
    holdout_start: AwareDatetime | None = None
    walk_forward: WalkForwardSpec | None = None
    tpe: TPEConfig | None = None
    pareto: bool = Field(default=False,strict=True)
    holdout_selection: Literal["primary","pareto_min_drawdown"] = "primary"
    holdout_max_drawdown_pct: Number | None = Field(default=None,ge=0,le=100)

    @field_validator("holdout_start")
    @classmethod
    def normalize_holdout(cls, value):
        return value.astimezone(UTC) if value is not None else None

    @model_validator(mode="after")
    def check_space(self):
        if (self.method=="tpe") != (self.tpe is not None):
            raise ValueError("Explicit pinned TPE configuration is required only for TPE")
        if self.holdout_selection=="pareto_min_drawdown" and not self.pareto:
            raise ValueError("Pareto selection requires Pareto objectives")
        if (self.holdout_selection!="primary" or self.holdout_max_drawdown_pct is not None) and not (self.holdout_start or self.walk_forward):
            raise ValueError("Holdout selection requires Out-of-Sample or Walk-Forward")
        if self.pareto and self.objective!="return_pct":
            raise ValueError("Pareto uses return_pct as the primary display objective")
        if self.holdout_start is not None and self.walk_forward is not None:
            raise ValueError("Holdout and Walk-Forward are mutually exclusive")
        targets = [(axis.scope, axis.indicator_id, axis.field) for axis in self.axes]
        if len(set(targets)) != len(targets):
            raise ValueError("Duplicate optimization target")
        if self.method == "grid" and self.cardinality > self.max_trials:
            raise ValueError("Grid exceeds max_trials; reduce the space or use Random/TPE search")
        return self

    @property
    def cardinality(self) -> int:
        return prod(len(axis.values) for axis in self.axes)

    @property
    def trial_count(self) -> int:
        return min(self.cardinality,self.max_trials)

    def indices(self) -> tuple[int, ...]:
        if self.method=="tpe":
            raise ValueError("Adaptive TPE indices depend on previous trials")
        if self.method == "grid" or self.cardinality <= self.max_trials:
            return tuple(range(self.cardinality))
        # Sample unique mixed-radix indices without materializing the Cartesian product.
        return tuple(sorted(Random(self.seed).sample(range(self.cardinality), self.max_trials)))

    def values_at(self, index: int) -> tuple[Decimal, ...]:
        if not 0 <= index < self.cardinality:
            raise ValueError("Candidate index out of range")
        result = []
        for axis in reversed(self.axes):
            index, digit = divmod(index, len(axis.values))
            result.append(axis.values[digit])
        return tuple(reversed(result))


MAX_PYTHON_TRIALS = 32
MAX_EXTENDED_PYTHON_TRIALS = 10_000
MAX_EXTENDED_PYTHON_BAR_EVALUATIONS = 20_000_000_000
MAX_EXTENDED_PYTHON_SECONDS = 30 * 24 * 60 * 60


class PythonResearchBudget(FrozenModel):
    # Explicit opt-in; old request/report snapshots keep their historical limits.
    bar_evaluations: int = Field(ge=1, le=MAX_EXTENDED_PYTHON_BAR_EVALUATIONS, strict=True)
    time_limit_seconds: int = Field(ge=0, le=MAX_EXTENDED_PYTHON_SECONDS, strict=True)



class PythonParameterAxis(FrozenModel):
    # Same stable axis key as the visual API, but the field names a Python
    # constructor kwarg (SDK) or numeric class parameter (Backtesting.py).
    scope: Literal["strategy","scenario"] = "strategy"
    indicator_id: Literal[None] = None
    field: str = Field(pattern=r"^[A-Za-z][A-Za-z0-9_]{0,63}$")
    value_type: Literal["int", "float"]
    values: tuple[Number, ...] = Field(min_length=1, max_length=64)

    @model_validator(mode="after")
    def check_values(self):
        if self.scope=="scenario":
            validate_scenario_axis(self)
            expected="int" if self.field in ("signal_timeframe","max_leverage") else "float"
            if self.value_type!=expected:
                raise ValueError("Incorrect scenario axis type")
            return self
        if self.field in {"environment", "self", "init", "next", "data", "orders", "trades",
                          "position", "equity", "closed_trades", "buy", "sell", "I"}:
            raise ValueError("Reserved Python parameter")
        if len(set(self.values)) != len(self.values):
            raise ValueError("Duplicate parameter value")
        if any(abs(v) > 10**12 for v in self.values):
            raise ValueError("Python numeric parameter exceeds bounds")
        if self.value_type == "int" and any(v != v.to_integral_value() for v in self.values):
            raise ValueError("Integer axis requires integer values")
        if self.value_type == "float" and len({float(v) for v in self.values}) != len(self.values):
            raise ValueError("Values collapse to duplicate Python floats")
        return self


class PythonOptimizationSpec(OptimizationSpec):
    kind: Literal["python"]
    axes: tuple[PythonParameterAxis, ...] = Field(min_length=1, max_length=8)
    max_trials: int = Field(default=16, ge=1, le=MAX_EXTENDED_PYTHON_TRIALS, strict=True)
    research_budget: PythonResearchBudget | None = None
    parallel_workers: int = Field(default=1, ge=1, le=8, strict=True)

    optimizer: Literal["platform", "native"] = "platform"

    @model_validator(mode="after")
    def check_native_mode(self):
        if self.optimizer=="native" and (self.method=="tpe" or self.pareto):
            raise ValueError("TPE and Pareto require platform optimizer")
        if self.parallel_workers > 1 and self.optimizer != "platform":
            raise ValueError("Parallel trials require platform optimizer")
        if self.research_budget is not None and self.optimizer != "platform":
            raise ValueError("Extended research budget is available for platform optimization")
        if self.research_budget is None and self.max_trials > MAX_PYTHON_TRIALS:
            raise ValueError("More than 32 trials requires an explicit extended research budget")
        if self.optimizer=="native" and has_scenario_axes(self):
            raise ValueError("Scenario axes require platform optimizer")
        if self.optimizer == "native" and (self.method != "grid" or self.cardinality > MAX_PYTHON_TRIALS):
            raise ValueError("Backtest.optimize requires a full grid of at most 32 candidates")
        if self.optimizer == "native" and any(axis.field in {
            "method", "maximize", "return_heatmap", "random_state", "constraint", "max_tries", "return_optimization"
        } for axis in self.axes):
            raise ValueError("Parameter conflicts with Backtest.optimize arguments")
        return self

    def parameters_at(self, index: int) -> dict[str, int | float]:
        return {axis.field: int(value) if axis.value_type == "int" else float(value)
                for axis, value in zip(self.axes, self.values_at(index), strict=True) if axis.scope=="strategy"}


class SamplingTrace(FrozenModel):
    proposal_number: int = Field(ge=0)
    duplicate_attempts: int = Field(ge=0,le=8)
    fallback: bool


class Trial(FrozenModel):
    index: int
    values: tuple[Decimal, ...]
    status: Literal["completed", "invalid", "unranked"]
    score: Decimal | None = None
    run_id: str | None = None
    trade_count: int | None = None
    final_equity: Decimal | None = None
    return_pct: Decimal | None = None
    net_profit: Decimal | None = None
    profit_factor: Decimal | None = None
    sharpe_ratio: Decimal | None = None
    max_drawdown_pct: Decimal | None = None
    reason: str | None = None
    scenario: CandidateScenario | None = None
    sampling: SamplingTrace | None = None


class HoldoutResult(FrozenModel):
    # input_id on the outer report belongs to the training segment.
    full_input_id: str
    input_id: str
    training_start: AwareDatetime
    start: AwareDatetime
    end: AwareDatetime
    warmup_start: AwareDatetime
    trial: Trial | None = None  # Only the highest ranked training candidate.


def slice_input(inputs: BacktestInput, warmup_start, start, end):
    dataset=inputs.dataset
    if not dataset.warmup_start<=warmup_start<=start<end<=dataset.end or start<dataset.start:
        raise ValueError("Segment outside frozen trading history")
    return BacktestInput(dataset=HistoricalDataset(
        instrument=dataset.instrument,warmup_start=warmup_start,start=start,end=end,
        candles=tuple(c for c in dataset.candles if warmup_start<=c.open_time and c.close_time<=end),
        marks=tuple(m for m in dataset.marks if warmup_start<m.close_time<=end),
        funding=tuple(f for f in dataset.funding if start<f.time<=end)),
        account_config_json=inputs.account_config_json)


def split_inputs(inputs: BacktestInput, split: AwareDatetime):
    """Physically separate history; warmup for validation comes only from the past."""
    dataset=inputs.dataset
    if not dataset.start < split < dataset.end:
        raise ValueError("Holdout start must be strictly inside the trading period")
    if split.microsecond or split.second % dataset.instrument.base_seconds:
        raise ValueError("Holdout start must align to the base timeframe")
    warmup=max(dataset.warmup_start,split-(dataset.start-dataset.warmup_start))

    return (slice_input(inputs,dataset.warmup_start,dataset.start,split),
            slice_input(inputs,warmup,split,dataset.end))


def complete_holdout(full, validation, ranking, evaluate, cancelled):
    if cancelled and cancelled():
        raise BacktestCancelled()
    trial=evaluate(validation,ranking[0]) if ranking else None
    if cancelled and cancelled():
        raise BacktestCancelled()
    return HoldoutResult(full_input_id=full.input_id,input_id=validation.input_id,
        training_start=full.dataset.start,start=validation.dataset.start,
        end=validation.dataset.end,warmup_start=validation.dataset.warmup_start,trial=trial)


class NativeOptimizationSummary(FrozenModel):
    version: Literal["0.6.6"]
    scores: tuple[Decimal | None, ...]
    best_index: int | None


class WalkForwardWindow(FrozenModel):
    index: int
    input_id: str  # Training input, as in a single holdout result.
    training_warmup_start: AwareDatetime
    trials: tuple[Trial, ...]
    ranking: tuple[int, ...]
    holdout: HoldoutResult
    pareto_front: tuple[int, ...] = ()
    native_result: NativeOptimizationSummary | None = None


class WalkForwardResult(FrozenModel):
    windows: tuple[WalkForwardWindow, ...]
    evaluated_windows: int
    skipped_windows: int
    unused_tail_minutes: int
    analytics: WalkForwardAnalytics | None = None


class OptimizationResult(FrozenModel):
    format_version: Literal["1"] = "1"
    input_id: str
    template: VisualStrategyDefinition
    spec: OptimizationSpec
    trials: tuple[Trial, ...]
    ranking: tuple[int, ...]  # Primary scalar ranking, separate from the Pareto front.
    pareto_front: tuple[int, ...] = ()
    holdout: HoldoutResult | None = None
    walk_forward_result: WalkForwardResult | None = None


def validate_targets(template, spec):
    indicators = {indicator.id: indicator for indicator in template.indicators}
    for axis in spec.axes:
        if axis.scope=="strategy" and axis.indicator_id is not None:
            indicator = indicators.get(axis.indicator_id)
            if indicator is None or axis.field not in type(indicator).model_fields:
                raise ValueError(f"Unknown optimization target: {axis.indicator_id}/{axis.field}")


def candidate_definition(template: VisualStrategyDefinition, spec: OptimizationSpec,
                         index: int) -> VisualStrategyDefinition:
    """Reconstruct any candidate for a subsequent independent backtest."""
    validate_targets(template, spec)
    payload = deepcopy(template.model_dump(mode="python"))
    indicators = {indicator["id"]: indicator for indicator in payload["indicators"]}
    payload["signal_timeframe"]=candidate_timeframe(template.signal_timeframe,spec,index)
    for axis, value in zip(spec.axes, spec.values_at(index), strict=True):
        if axis.scope=="scenario": continue
        target = payload["risk"] if axis.indicator_id is None else indicators[axis.indicator_id]
        if axis.field in INTEGER_FIELDS:
            if value != value.to_integral_value():
                raise ValueError(f"{axis.field} requires an integer")
            value = int(value)
        target[axis.field] = value
    return VisualStrategyDefinition.model_validate(payload)


def _check_market(inputs, definition):
    market = inputs.dataset.instrument.market
    leverage = definition.risk.leverage
    if market == "spot" and (definition.short_entry is not None or leverage != 1):
        raise ValueError("Spot visual strategies support long entries with leverage 1 only")
    if market == "futures" and leverage != 1:
        raise ValueError("MOEX futures use contract guarantee margin, not leverage")
    if leverage > inputs.account_config().max_leverage:
        raise ValueError("Strategy leverage exceeds account limit")


def _trial(inputs, template, spec, index, cancelled, observer=None):
    values = spec.values_at(index)
    try:
        definition = candidate_definition(template, spec, index)
        inputs=candidate_inputs(inputs,spec,index) if has_scenario_axes(spec) else inputs
        _check_market(inputs, definition)
    except ValidationError as exc:
        reason = "; ".join(e["msg"] for e in exc.errors(include_input=False, include_url=False))
        return Trial(index=index, values=values, status="invalid", reason=reason)
    except ValueError as exc:
        return Trial(index=index, values=values, status="invalid", reason=str(exc))

    # Do not hide unexpected execution/data errors as invalid parameter combinations.
    run = run_visual(inputs, definition, cancelled=cancelled)
    if observer is not None:
        observer(run.equity_history, inputs.account_config().balance)
    moex = run.instrument.exchange == Exchange.MOEX
    with localcontext(Context(prec=28, rounding=ROUND_HALF_EVEN)):
        # Same statistics as build_report, but retain only bounded chart samples.
        stats = report(run.trades, run.equity_history, inputs.account_config().balance,
                       252 if moex else 365, "Europe/Moscow" if moex else "UTC",
                       curve_stride=max(1, len(run.equity_history)))
    trial=score_trial(spec, index, values, run.run_id, stats)
    if has_scenario_axes(spec):
        trial=trial.model_copy(update={"scenario":CandidateScenario(input_id=run.input_id,signal_timeframe=definition.signal_timeframe,config=inputs.account_config())})
    return trial


def score_trial(spec, index, values, run_id, stats):
    metrics = {key: stats[key] for key in ("return_pct", "max_drawdown_pct", "sharpe_ratio")}
    metrics.update({key: stats["overall"][key] for key in ("profit_factor", "net_profit")})
    trade_count = stats["overall"]["trade_count"]
    score = metrics[spec.objective]
    reason = None
    if trade_count < spec.min_trades:
        reason = "Minimum closed trade count not reached"
    elif score is None or not score.is_finite():
        reason = "Objective undefined"
    return Trial(index=index, values=values, status="unranked" if reason else "completed",
                 score=None if reason else score, run_id=run_id, trade_count=trade_count,
                 final_equity=stats["final_equity"], reason=reason, **metrics)


def optimize_visual(inputs: BacktestInput, template: VisualStrategyDefinition,
                    spec: OptimizationSpec, *, cancelled: Callable[[], bool] | None = None,
                    progress: Callable[[int, int], None] | None = None, holdout_observer=None) -> OptimizationResult:
    """Run sequential independent trials; cancellation raises, with no partial result."""
    if spec.walk_forward is not None:
        from app.strategies.walk_forward import optimize_walk_forward
        return optimize_walk_forward(inputs,template,spec,cancelled=cancelled,progress=progress)
    template = VisualStrategyDefinition.model_validate_json(template.model_dump_json())
    validate_targets(template, spec)
    validate_scenario_plan(spec,inputs.dataset.instrument,inputs.account_config())
    indices = spec.indices() if spec.method!="tpe" else None
    full=inputs
    validation=None
    if spec.holdout_start is not None:
        inputs,validation=split_inputs(full,spec.holdout_start)
    total=spec.trial_count+int(validation is not None)
    evaluations=len(inputs.dataset.candles)*spec.trial_count+(len(validation.dataset.candles) if validation else 0)
    if evaluations > MAX_BAR_EVALUATIONS:
        raise ValueError("Optimization exceeds candle-evaluation budget")
    trials = []
    if progress:
        progress(0, total)
    planner=None
    if spec.method=="tpe":
        from app.strategies.tpe import TPEPlanner
        planner=TPEPlanner(spec)
    def check():
        if cancelled and cancelled():
            raise BacktestCancelled()
    for ordinal in range(spec.trial_count):
        check()
        index=planner.ask(check) if planner else indices[ordinal]
        trial=_trial(inputs,template,spec,index,cancelled)
        if planner: trial=planner.tell(trial)
        trials.append(trial)
        if progress:
            progress(len(trials), total)
    if cancelled and cancelled():
        raise BacktestCancelled()
    ranking=rank_trials(spec,trials)
    holdout=None
    if validation is not None:
        holdout=complete_holdout(full,validation,select_holdout(spec,trials,ranking),
            lambda segment,index:_trial(segment,template,spec,index,cancelled,holdout_observer),cancelled)
        if progress: progress(total,total)
    return OptimizationResult(input_id=inputs.input_id, template=template, spec=spec,
                              trials=tuple(trials), ranking=ranking,holdout=holdout,pareto_front=pareto_front(spec,trials))


def rank_trials(spec,trials):
    eligible = [trial for trial in trials if trial.status == "completed"]
    # Decimal.copy_negate is exact even under a caller's low-precision decimal context.
    eligible.sort(key=lambda t: (t.score if spec.objective == "max_drawdown_pct"
                                 else t.score.copy_negate(), t.index))
    return tuple(t.index for t in eligible)


def pareto_front(spec,trials):
    """Exact Decimal nondominance: maximize return, minimize drawdown.
    Equal coordinates are equivalent nondominated candidates, not duplicates.
    O(n log n), independent of any binary-float sampler rounding.
    """
    if not spec.pareto:
        return ()
    eligible=[t for t in trials if t.status=="completed"
              and t.return_pct is not None and t.return_pct.is_finite()
              and t.max_drawdown_pct is not None and t.max_drawdown_pct.is_finite()]
    eligible.sort(key=lambda t:(t.return_pct.copy_negate(),t.max_drawdown_pct,t.index))
    front=[]
    best_drawdown=None
    for _,group in groupby(eligible,key=lambda t:t.return_pct):
        rows=list(group)
        lowest=rows[0].max_drawdown_pct
        if best_drawdown is None or lowest<best_drawdown:
            front.extend(t.index for t in rows if t.max_drawdown_pct==lowest)
            best_drawdown=lowest
    return tuple(front)


def select_holdout(spec,trials,ranking):
    """Select exactly one candidate from IS, before any OOS execution."""
    eligible={t.index:t for t in trials if t.status=="completed"}
    if spec.holdout_max_drawdown_pct is not None:
        eligible={i:t for i,t in eligible.items() if t.max_drawdown_pct is not None
                  and t.max_drawdown_pct<=spec.holdout_max_drawdown_pct}
    if spec.holdout_selection=="pareto_min_drawdown":
        front=pareto_front(spec,eligible.values())
        return tuple(sorted(front,key=lambda i:(eligible[i].max_drawdown_pct,
                           eligible[i].return_pct.copy_negate(),i)))
    return tuple(i for i in ranking if i in eligible)
