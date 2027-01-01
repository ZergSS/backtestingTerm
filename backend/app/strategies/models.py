"""Public contracts for the versioned strategy workbench."""
import ast
from typing import Annotated, Literal

from pydantic import AwareDatetime, Field, model_validator, field_validator

from app.backtest.data import FrozenModel, InstrumentKey, normalize_period, validate_account_settings
from app.models.market import Timeframe
from app.history_period import validate_online_period
from app.strategies.optimization import OptimizationSpec, PythonOptimizationSpec, PythonParameterAxis, Number, CandidateScenario
from app.strategies.visual import VisualStrategyDefinition
from app.trading import AccountConfig
from app.project_snapshot import SHA,MODULE,CLASS,Engine,strategy_wrapper


class ResearchOrigin(FrozenModel):
    optimization_id: str = Field(pattern=r"^[a-f0-9]{32}$")
    candidate_index: int = Field(ge=0)
    window: int | None = Field(default=None,ge=0,le=15)
    source_revision: int | None = Field(default=None,ge=1)
    scenario: CandidateScenario


class VisualDraft(FrozenModel):
    kind: Literal["visual"]
    definition: VisualStrategyDefinition
    research_origin: ResearchOrigin | None = None

    @property
    def title(self):
        return self.definition.name


def python_syntax_diagnostic(source: str):
    """Parse only; never import, evaluate or execute user code."""
    try:
        ast.parse(source, filename="strategy.py")
    except SyntaxError as exc:
        line=max(1,exc.lineno or 1)
        column=max(1,exc.offset or 1)
        return {"message":exc.msg,"line":line,"column":column,
                "end_line":max(line,exc.end_lineno or line),
                "end_column":max(1,exc.end_offset or column+1)}
    except (ValueError,RecursionError):
        return {"message":"Invalid Python source","line":1,"column":1,"end_line":1,"end_column":2}
    return None


class PythonSyntaxRequest(FrozenModel):
    source: str = Field(max_length=65536)


class SavedPythonParameter(FrozenModel):
    value_type: Literal["int", "float"]
    value: Number

    def python_value(self):
        return int(self.value) if self.value_type=="int" else float(self.value)


class PythonDraft(FrozenModel):
    kind: Literal["python"]
    name: str = Field(min_length=1,max_length=100)
    description: str = Field(default="",max_length=2000)
    source: str = Field(min_length=1,max_length=65536)
    signal_timeframe: Timeframe = Timeframe.M5
    require_full_coverage: bool = False
    environment_image: str | None = Field(default=None,pattern=r"^sha256:[a-f0-9]{64}$")
    engine: Engine = "sdk"
    project_snapshot: str | None = Field(default=None,pattern=SHA)
    project_module: str | None = Field(default=None,pattern=MODULE,max_length=128)
    project_class: str | None = Field(default=None,pattern=CLASS)

    # Decimal strings + explicit types survive JSON/JavaScript round trips.
    parameters: dict[str, SavedPythonParameter] = Field(default_factory=dict, max_length=8)
    research_origin: ResearchOrigin | None = None

    @field_validator("parameters")
    @classmethod
    def validate_parameters(cls, values):
        for key, parameter in values.items():
            PythonParameterAxis(field=key, value_type=parameter.value_type, values=(parameter.value,))
        return values

    def python_parameters(self):
        return {key: parameter.python_value() for key, parameter in self.parameters.items()}

    def candidate_parameters(self, spec, index):
        return {**self.python_parameters(), **spec.parameters_at(index)}

    def candidate_saved_parameters(self, spec, index):
        return {**self.parameters, **{axis.field: SavedPythonParameter(value_type=axis.value_type,value=value)
            for axis,value in zip(spec.axes,spec.values_at(index),strict=True) if axis.scope=="strategy"}}

    def validate_sweep(self, spec):
        names = set(self.parameters) | {a.field for a in spec.axes if a.scope=="strategy"}
        if len(names) > 8:
            raise ValueError("At most 8 fixed and optimized Python parameters in total")
        if spec.optimizer == "native" and names & {
            "method", "maximize", "return_heatmap", "random_state", "constraint", "max_tries", "return_optimization"
        }:
            raise ValueError("Parameter conflicts with Backtest.optimize arguments")

    @property
    def title(self):
        return self.name

    @model_validator(mode="after")
    def check_syntax(self):
        # Syntax only, never compile/execute/import user source here.
        if self.project_snapshot:
            if not self.environment_image or not self.project_module or not self.project_class or self.source!=strategy_wrapper(self.project_module,self.project_class):
                raise ValueError("Published project entry point is immutable")
        elif self.project_module or self.project_class or self.engine != "sdk":
            raise ValueError("Project entry point requires a snapshot")
        diagnostic=python_syntax_diagnostic(self.source)
        if diagnostic:
            raise ValueError(f"Python syntax at line {diagnostic['line']}: {diagnostic['message']}")
        return self


StrategyDraft = Annotated[VisualDraft | PythonDraft,Field(discriminator="kind")]


class SaveCandidate(FrozenModel):
    expected_revision: int = Field(ge=1, strict=True)
    source_revision: int | None = Field(default=None,ge=1,strict=True)


class ReviseStrategy(FrozenModel):
    expected_revision: int = Field(ge=1)
    draft: StrategyDraft


class SpecificationOrigin(FrozenModel):
    # Current values are an operator-selected assumption, never historical proof.
    instrument: InstrumentKey
    observed_at: AwareDatetime
    fields: dict[str, Number] = Field(max_length=16)
    mode: Literal["current_snapshot","manual_override"]

    @model_validator(mode="after")
    def check_fields(self):
        allowed={"price_step","quantity_step","min_quantity","min_notional","max_leverage",
                 "leverage_step","contract_margin","tick_value","min_price","max_price",
                 "max_quantity","max_market_quantity"}
        if not self.fields or not set(self.fields)<=allowed:
            raise ValueError("Invalid specification provenance fields")
        return self


class RunRequest(FrozenModel):
    strategy_id: str = Field(min_length=32,max_length=32,pattern=r"^[a-f0-9]{32}$")
    revision: int = Field(ge=1)
    instrument: InstrumentKey
    warmup_start: AwareDatetime
    start: AwareDatetime
    end: AwareDatetime
    config: AccountConfig
    archive_dataset_id: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")
    specification_origin: SpecificationOrigin | None = None

    @model_validator(mode="after")
    def validate_request(self):
        warmup,start,end=normalize_period(self.instrument,self.warmup_start,self.start,self.end)
        if self.instrument.base_timeframe!=Timeframe.M1:
            raise ValueError("Online workbench currently loads 1m base history")
        validate_online_period(warmup,start,end)
        validate_account_settings(self.instrument,self.config)
        origin=self.specification_origin
        if origin is not None:
            if origin.instrument!=self.instrument:
                raise ValueError("Specification instrument mismatch")
            if origin.mode=="current_snapshot" and any(getattr(self.config,k)!=v for k,v in origin.fields.items()):
                raise ValueError("Changed specification fields require manual_override")
        if self.archive_dataset_id and (self.config.historical_risk or self.config.use_risk_tiers):
            raise ValueError("Frozen OHLCV datasets support scenario risk only")
        return self


class OptimizationRequest(FrozenModel):
    run: RunRequest
    spec: PythonOptimizationSpec | OptimizationSpec

    @model_validator(mode="after")
    def validate_holdout(self):
        if self.spec.walk_forward is not None:
            self.spec.walk_forward.periods(self.run.start,self.run.end)
        split=self.spec.holdout_start
        if split is not None:
            if not self.run.start < split < self.run.end:
                raise ValueError("Holdout start must be strictly inside the trading period")
            if split.microsecond or split.second % self.run.instrument.base_seconds:
                raise ValueError("Holdout start must align to the base timeframe")
        return self
