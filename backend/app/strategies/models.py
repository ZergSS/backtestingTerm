"""Public contracts for the versioned strategy workbench."""
import ast
from datetime import UTC, datetime, timedelta
from typing import Annotated, Literal

from pydantic import AwareDatetime, Field, model_validator

from app.backtest.data import FrozenModel, InstrumentKey, normalize_period, validate_account_settings
from app.models.market import Timeframe
from app.strategies.visual import VisualStrategyDefinition
from app.trading import AccountConfig


class VisualDraft(FrozenModel):
    kind: Literal["visual"]
    definition: VisualStrategyDefinition

    @property
    def title(self):
        return self.definition.name


class PythonDraft(FrozenModel):
    kind: Literal["python"]
    name: str = Field(min_length=1,max_length=100)
    description: str = Field(default="",max_length=2000)
    source: str = Field(min_length=1,max_length=65536)
    signal_timeframe: Timeframe = Timeframe.M5
    require_full_coverage: bool = False

    @property
    def title(self):
        return self.name

    @model_validator(mode="after")
    def check_syntax(self):
        # Syntax only, never compile/execute/import user source here.
        try:
            ast.parse(self.source,filename="strategy.py")
        except (SyntaxError,ValueError,RecursionError) as exc:
            if isinstance(exc,SyntaxError):
                raise ValueError(f"Python syntax at line {exc.lineno}: {exc.msg}") from exc
            raise ValueError("Invalid Python source") from exc
        return self


StrategyDraft = Annotated[VisualDraft | PythonDraft,Field(discriminator="kind")]


class ReviseStrategy(FrozenModel):
    expected_revision: int = Field(ge=1)
    draft: StrategyDraft


class RunRequest(FrozenModel):
    strategy_id: str = Field(min_length=32,max_length=32,pattern=r"^[a-f0-9]{32}$")
    revision: int = Field(ge=1)
    instrument: InstrumentKey
    warmup_start: AwareDatetime
    start: AwareDatetime
    end: AwareDatetime
    config: AccountConfig

    @model_validator(mode="after")
    def validate_request(self):
        warmup,start,end=normalize_period(self.instrument,self.warmup_start,self.start,self.end)
        if self.instrument.base_timeframe!=Timeframe.M1:
            raise ValueError("Online workbench currently loads 1m base history")
        if end>datetime.now(UTC) or end-warmup>timedelta(days=90):
            raise ValueError("Use historical dates; trading plus warmup is limited to 90 days")
        validate_account_settings(self.instrument,self.config)
        return self
