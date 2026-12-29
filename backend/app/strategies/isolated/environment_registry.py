"""Small operator-owned allowlist of immutable Python runner images.

The web backend only reads it; the host installer publishes it atomically.
"""
import json
import os
from pathlib import Path
import re
import stat

from pydantic import Field, field_validator, model_validator

from app.backtest.data import FrozenModel
from app.project_snapshot import Engine

IMAGE_PATTERN=r"^sha256:[a-f0-9]{64}$"
NAME_PATTERN=r"^[a-z0-9][a-z0-9-]{0,47}$"
REGISTRY_NAME="environments.json"
MAX_REGISTRY=256*1024
MAX_PROFILES=100
PIN=re.compile(r"^([A-Za-z0-9][A-Za-z0-9._-]{0,79})==(\d+(?:\.\d+)*(?:(?:a|b|rc)\d+)?(?:\.post\d+)?(?:\.dev\d+)?)$")
MODULE=re.compile(r"^[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)*$")


def normalize_requirements(lines):
    pins={}
    for raw in lines:
        line=raw.strip()
        if not line or line.startswith("#"):
            continue
        match=PIN.fullmatch(line)
        if not match or len(line)>130:
            raise ValueError("Only exact PyPI pins name==version are supported (no URLs, extras or options)")
        name=re.sub(r"[-_.]+","-",match[1]).lower()
        if name in pins:
            raise ValueError("Duplicate package: "+name)
        pins[name]=match[2]
    if not 1<=len(pins)<=32:
        raise ValueError("Choose 1–32 pinned packages")
    return [f"{name}=={version}" for name,version in sorted(pins.items())]


def normalize_imports(values):
    if not 1<=len(values)<=32 or any(len(v)>100 or not MODULE.fullmatch(v) for v in values):
        raise ValueError("Specify 1–32 valid Python module names to smoke-test")
    return sorted(set(values))


class PythonEnvironment(FrozenModel):
    name: str=Field(pattern=NAME_PATTERN)
    image_id: str=Field(pattern=IMAGE_PATTERN)
    base_image_id: str=Field(pattern=IMAGE_PATTERN)
    requirements: list[str]=Field(max_length=32)
    imports: list[str]=Field(max_length=32)
    packages: dict[str,str]=Field(max_length=256)
    created_at: str=Field(max_length=40)
    engine: Engine = "sdk"
    project_sha: str | None=Field(default=None,pattern=r"^[a-f0-9]{64}$")
    python_version: str | None=Field(default=None,pattern=r"^3\.(11|12|13|14)$")
    project_module: str | None=Field(default=None,max_length=128)
    project_class: str | None=Field(default=None,max_length=80)

    @model_validator(mode="after")
    def check_kind(self):
        if self.project_sha:
            if not self.python_version or not self.project_module or not self.project_class or self.requirements or self.imports or self.packages:
                raise ValueError("Invalid project image profile")
        elif not self.requirements or not self.imports or not self.packages or self.python_version or self.project_module or self.project_class or self.engine != "sdk":
            raise ValueError("Invalid library environment profile")
        return self

    @field_validator("requirements")
    @classmethod
    def pins(cls,values):
        return normalize_requirements(values) if values else []

    @field_validator("imports")
    @classmethod
    def modules(cls,values):
        return normalize_imports(values) if values else []

    @field_validator("packages")
    @classmethod
    def package_metadata(cls,values):
        if any(not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,99}",name) or not 1<=len(version)<=100
               for name,version in values.items()):
            raise ValueError("Invalid installed package metadata")
        return values


def read_registry(path,*,owner=None):
    """Missing file means base runner only. Malformed files fail closed."""
    try:
        fd=os.open(path,os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK)
    except FileNotFoundError:
        return []
    with os.fdopen(fd,"rb") as stream:
        info=os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_mode&0o077 or (owner is not None and info.st_uid!=owner):
            raise ValueError("Environment registry must be an operator-owned private regular file")
        raw=stream.read(MAX_REGISTRY+1)
    if len(raw)>MAX_REGISTRY:
        raise ValueError("Environment registry exceeds size limit")
    obj=json.loads(raw)
    if (not isinstance(obj,dict) or set(obj)!={"version","profiles"} or obj["version"]!=1
            or not isinstance(obj["profiles"],list) or len(obj["profiles"])>MAX_PROFILES):
        raise ValueError("Invalid environment registry")
    profiles=[PythonEnvironment.model_validate(row) for row in obj["profiles"]]
    if len({p.image_id for p in profiles})!=len(profiles):
        raise ValueError("Duplicate environment image")
    return profiles


def registry_path(socket_path):
    return Path(socket_path).parent/REGISTRY_NAME
