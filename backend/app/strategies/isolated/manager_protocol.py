"""Public bounded build request; no image, path, URL or Docker arguments."""
from typing import Annotated,Literal
from pydantic import Field,model_validator
from app.backtest.data import FrozenModel
from app.strategies.isolated.environment_registry import NAME_PATTERN,normalize_requirements,normalize_imports

MAX_MANAGER_REQUEST=3*1024*1024  # bounded project snapshot transport
MAX_MANAGER_REPLY=32*1024


class EnvironmentBuildRequest(FrozenModel):
    name: str=Field(pattern=NAME_PATTERN)
    preset: Literal["standard","technical"] | None=None
    requirements: list[Annotated[str,Field(max_length=180)]]=Field(default_factory=list,max_length=64)
    imports: list[Annotated[str,Field(max_length=100)]]=Field(default_factory=list,max_length=32)

    @model_validator(mode="after")
    def check_packages(self):
        if self.preset:
            if self.requirements or self.imports:
                raise ValueError("A preset cannot be combined with custom packages")
        else:
            normalize_requirements(self.requirements)
            normalize_imports(self.imports)
        return self
