"""Portable bounded project snapshot and validation shared across trust boundaries."""
from __future__ import annotations
import hashlib
import json
import re
import tomllib
from urllib.parse import urlsplit
from pathlib import PurePosixPath
from typing import Literal

from packaging.requirements import Requirement
from pydantic import BaseModel, ConfigDict, Field

NAME = r"^[a-z0-9][a-z0-9-]{0,47}$"
SHA = r"^[a-f0-9]{64}$"
MODULE = r"^[A-Za-z_][A-Za-z0-9_]*(\.[A-Za-z_][A-Za-z0-9_]*){0,7}$"
CLASS = r"^[A-Za-z_][A-Za-z0-9_]{0,79}$"
MAX_SNAPSHOT = 2 * 1024 * 1024
MAX_FILES = 160
TEXT = {".py", ".pyi", ".json", ".toml", ".csv", ".txt", ".yaml", ".yml", ".ini", ".md"}
PART = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,119}")
BLOCK = {"__pycache__", "build", "dist", "node_modules"}


Engine = Literal["sdk", "backtesting"]


class CheckProject(BaseModel):
    model_config = ConfigDict(extra="forbid")
    module: str = Field(pattern=MODULE, max_length=128)
    class_name: str = Field(pattern=CLASS)
    engine: Engine = "sdk"


class SnapshotId(BaseModel):
    model_config = ConfigDict(extra="forbid")
    snapshot: str = Field(pattern=SHA)


class ProjectSnapshot(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(pattern=NAME)
    python: Literal["3.11", "3.12", "3.13", "3.14"]
    module: str = Field(pattern=MODULE, max_length=128)
    class_name: str = Field(pattern=CLASS)
    engine: Engine = "sdk"
    files: dict[str, str] = Field(min_length=3, max_length=MAX_FILES)


def allowed_path(path):
    if path in ("pyproject.toml", "uv.lock"):
        return True
    parts = path.split("/")
    return (len(path) <= 512 and len(parts) <= 10
            and all(PART.fullmatch(p) and p not in BLOCK for p in parts)
            and PurePosixPath(path).suffix.lower() in TEXT
            and (parts[0] in ("src", "tests") or len(parts) == 1 and path.endswith(".py")))


def validate_requirements(lines):
    if not isinstance(lines, list) or len(lines) > 64:
        raise ValueError("Invalid dependency list")
    for line in lines:
        if not isinstance(line, str) or len(line) > 180:
            raise ValueError("Invalid dependency")
        req = Requirement(line)
        if req.url or req.marker:
            raise ValueError("Only PyPI package requirements are allowed")


def validate_lock(lock, project):
    if lock.get("version") != 1 or not isinstance(lock.get("package"), list):
        raise ValueError("Invalid uv.lock")
    if len(lock["package"]) > 2048:
        raise ValueError("Too many locked packages")
    root_count = 0
    for package in lock["package"]:
        source = package.get("source")
        if source == {"virtual": "."} and package.get("name") == project:
            root_count += 1
        elif source not in ({"registry": "https://pypi.org/simple"}, {"registry": "https://pypi.org/simple/"}):
            raise ValueError("Lock contains a non-PyPI source")
        # No local paths, VCS or direct URL source; artifact URLs must
        # be ordinary hashed PyPI downloads, not arbitrary build endpoints.
        artifacts = package.get("wheels", [])
        if package.get("sdist"):
            artifacts = [*artifacts, package["sdist"]]
        for artifact in artifacts:
            url = urlsplit(artifact.get("url", ""))
            if (url.scheme != "https" or url.netloc != "files.pythonhosted.org"
                    or not url.path.startswith("/packages/") or url.query or url.fragment
                    or not re.fullmatch(r"sha256:[a-f0-9]{64}", artifact.get("hash", ""))):
                raise ValueError("Lock contains an unapproved artifact")
    if root_count != 1:
        raise ValueError("Lock must contain the virtual project")
    # Recursively exclude hidden direct-source metadata in transitive entries.
    def walk(value, depth=0):
        if depth > 30:
            raise ValueError("Lock too deeply nested")
        if isinstance(value, dict):
            for key, v in value.items():
                if key in {"git", "path", "directory", "editable", "url"}:
                    if key != "url" or not isinstance(v, str) or not v.startswith("https://files.pythonhosted.org/packages/"):
                        raise ValueError("Unsupported lock source")
                walk(v, depth+1)
        elif isinstance(value, list):
            for child in value:
                walk(child, depth+1)
    walk(lock)


def canonical(snapshot):
    raw = json.dumps(snapshot.model_dump(exclude={"engine"} if snapshot.engine == "sdk" else set()), sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()
    if len(raw) > MAX_SNAPSHOT:
        raise ValueError("Project snapshot exceeds 2 MiB")
    return raw


def validate_snapshot(snapshot):
    raw = canonical(snapshot)
    for path, content in snapshot.files.items():
        limit = 1024*1024 if path == "uv.lock" else 256*1024
        if not allowed_path(path) or "\x00" in content or len(content.encode()) > limit:
            raise ValueError("Unsupported or oversized snapshot file: " + path)
    config = tomllib.loads(snapshot.files["pyproject.toml"])
    project = config.get("project", {})
    allowed = {"project", "dependency-groups", "tool"}
    if set(config)-allowed or set(project) != {"name", "version", "requires-python", "dependencies"}:
        raise ValueError("Unsupported project configuration")
    if project["name"] != snapshot.name or project["version"] != "0.1.0":
        raise ValueError("Project identity changed")
    minor = int(snapshot.python.split(".")[1])
    if project["requires-python"] != f">={snapshot.python},<3.{minor+1}" or config.get("tool") != {"uv":{"package":False}}:
        raise ValueError("Unsupported Python configuration")
    validate_requirements(project["dependencies"])
    groups = config.get("dependency-groups", {})
    if set(groups)-{"dev"}:
        raise ValueError("Only the dev dependency group is supported")
    validate_requirements(groups.get("dev", []))
    validate_lock(tomllib.loads(snapshot.files["uv.lock"]), snapshot.name)
    if snapshot.engine == "backtesting":
        from packaging.utils import canonicalize_name
        if not any(canonicalize_name(Requirement(req).name) == "backtesting" for req in project["dependencies"]):
            raise ValueError("Backtesting.py must be a Runtime dependency")
    path = snapshot.module.replace(".", "/")
    if not any(candidate in snapshot.files for candidate in (path+".py", "src/"+path+".py", path+"/__init__.py", "src/"+path+"/__init__.py")):
        raise ValueError("Entry module not found in snapshot")
    return hashlib.sha256(raw).hexdigest()


def read_snapshot(path, expected):
    raw = path.read_bytes()
    if len(raw) > MAX_SNAPSHOT or hashlib.sha256(raw).hexdigest() != expected:
        raise ValueError("Snapshot hash mismatch")
    snap = ProjectSnapshot.model_validate_json(raw)
    if validate_snapshot(snap) != expected:
        raise ValueError("Invalid snapshot")
    return snap


def strategy_wrapper(module,class_name):
    if not re.fullmatch(MODULE,module) or not re.fullmatch(CLASS,class_name):
        raise ValueError("Invalid entry point")
    return (f"from importlib import import_module as _import_module\n"
            f"_ProjectStrategy = getattr(_import_module({module!r}), {class_name!r})\n"
            "class PublishedStrategy(_ProjectStrategy):\n    pass\n")
