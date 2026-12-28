"""Local uv project workspace. No broker, credentials or Docker socket."""
from __future__ import annotations

import json
import hashlib
import os
from pathlib import Path
import re
import subprocess
from threading import Lock, Thread
import tomllib
from typing import Literal

from fastapi import FastAPI, HTTPException
from packaging.requirements import Requirement, InvalidRequirement
from packaging.utils import canonicalize_name
from pydantic import BaseModel, ConfigDict, Field
try:
    from . import python_project_files as files
except ImportError:  # standalone workspace container
    import python_project_files as files

NAME = r"^[a-z0-9][a-z0-9-]{0,47}$"
PYTHONS = ("3.11", "3.12", "3.13", "3.14")
MAX_FILE = 256 * 1024
MAX_PACKAGES = 64
ROOT = Path(os.environ.get("PYTHON_PROJECTS_ROOT", "/workspace/projects"))


class CreateProject(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(pattern=NAME)
    python: Literal["3.11", "3.12", "3.13", "3.14"] = "3.12"
    dependencies: list[str] = Field(default_factory=list, max_length=MAX_PACKAGES)


class PackageAction(BaseModel):
    model_config = ConfigDict(extra="forbid")
    action: Literal["add", "remove", "sync"]
    package: str = Field(default="", max_length=180)


def dependencies(values):
    """Only public-index requirement names, extras, and version specifiers."""
    result = {}
    if len(values) > MAX_PACKAGES:
        raise ValueError("Too many dependencies")
    for value in values:
        if not isinstance(value, str) or len(value) > 180:
            raise ValueError("Invalid dependency")
        try:
            req = Requirement(value)
        except InvalidRequirement as exc:
            raise ValueError("Invalid dependency: " + value) from exc
        if req.url or req.marker or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._-]*", req.name):
            raise ValueError("Only PyPI package names, extras and versions are supported")
        key = canonicalize_name(req.name)
        if key in result:
            raise ValueError("Duplicate dependency: " + key)
        result[key] = str(req)
    return list(result.values())


def project_toml(name, version, values):
    next_version = f"3.{int(version.split('.')[1])+1}"
    lines = ["[project]", f'name = "{name}"', 'version = "0.1.0"',
             f'requires-python = ">={version},<{next_version}"', "dependencies = ["]
    lines += ["    " + json.dumps(x) + "," for x in values]
    return "\n".join(lines + ["]", "", "[tool.uv]", "package = false", ""])


def atomic_write(path, data):
    if path.is_symlink() or (path.exists() and not path.is_file()):
        raise ValueError("Expected regular file")
    temp = path.with_name(path.name + ".tmp")
    if temp.is_symlink():
        raise ValueError("Unsafe temporary path")
    temp.write_text(data, encoding="utf-8")
    temp.replace(path)


def read_small(path):
    if path.is_symlink() or not path.is_file() or path.stat().st_size > MAX_FILE:
        raise ValueError("Invalid or oversized project file")
    return path.read_text(encoding="utf-8")


def file_sha(path):
    if path.is_symlink() or not path.is_file() or path.stat().st_size > 32*1024*1024:
        return None
    return hashlib.sha256(path.read_bytes()).hexdigest()


class Projects:
    def __init__(self, root, runner=None):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        self.state = self.root / ".manager"
        self.state.mkdir(exist_ok=True)
        self.lock = Lock()
        self.active = None
        self.runner = runner or self.run_uv
        for path in self.state.glob("*.json"):
            try:
                meta = json.loads(read_small(path))
                if meta["status"] == "installing":
                    meta.update(status="failed", error="Workspace restarted; synchronize again")
                    self.save(meta)
            except (OSError, ValueError, KeyError):
                continue

    def folder(self, name):
        if not re.fullmatch(NAME, name):
            raise HTTPException(404, "Project not found")
        path = self.root / name
        if path.is_symlink():
            raise HTTPException(422, "Invalid project folder")
        return path

    def save(self, meta):
        atomic_write(self.state / (meta["name"] + ".json"), json.dumps(meta, ensure_ascii=False))

    def load(self, name):
        self.folder(name)
        try:
            return json.loads(read_small(self.state / (name + ".json")))
        except (OSError, ValueError):
            raise HTTPException(404, "Project not found")

    def detail(self, name):
        meta = self.load(name)
        path = self.folder(name)
        try:
            config = read_small(path / "pyproject.toml")
        except (OSError, ValueError):
            config = ""
        log = self.state / (name + ".log")
        tail = ""
        if log.is_file() and not log.is_symlink():
            with log.open("rb") as stream:
                stream.seek(max(0, log.stat().st_size - 12000))
                tail = stream.read(12000).decode("utf-8", "replace")
        locked = (path / "uv.lock").is_file() and not (path / "uv.lock").is_symlink()
        if meta["status"] == "ready" and (not locked or
                meta.get("config_sha") != hashlib.sha256(config.encode()).hexdigest() or
                meta.get("lock_sha") != file_sha(path / "uv.lock")):
            meta = {**meta, "status": "outdated"}
        return {**meta, "path": str(path), "interpreter": str(path / ".venv/bin/python"),
                "service": "python-projects", "pyproject": config, "log": tail,
                "locked": locked}

    def list(self):
        return [self.detail(p.stem) for p in sorted(self.state.glob("*.json"))
                if re.fullmatch(NAME, p.stem)]

    def ensure_idle(self):
        if self.active is not None:
            raise HTTPException(409, "Another project installation is in progress")

    def create(self, req):
        values = dependencies(req.dependencies)
        with self.lock:
            self.ensure_idle()
            path = self.folder(req.name)
            if path.exists() or (self.state / (req.name + ".json")).exists():
                raise HTTPException(409, "Project already exists")
            path.mkdir()
            (path / "src").mkdir()
            (path / "tests").mkdir()
            (path / ".vscode").mkdir()
            atomic_write(path / "pyproject.toml", project_toml(req.name, req.python, values))
            atomic_write(path / ".python-version", req.python + "\n")
            atomic_write(path / ".gitignore", ".venv/\n__pycache__/\n.pytest_cache/\n")
            atomic_write(path / ".vscode/settings.json", json.dumps({
                "python.defaultInterpreterPath": "${workspaceFolder}/.venv/bin/python"
            }, indent=2))
            atomic_write(path / "src/strategy.py", '"""Strategy entry point; connect an engine after development."""\n')
            atomic_write(path / "README.md", f"# {req.name}\n\nPython {req.python}. Use uv sync --locked.\n")
            meta = {"name": req.name, "python": req.python, "dependencies": values,
                    "status": "installing", "error": None}
            self.start(meta)
        return self.detail(req.name)

    def action(self, name, req):
        with self.lock:
            self.ensure_idle()
            meta = self.load(name)
            path = self.folder(name)
            # VS Code changes to supported dependency fields may be synchronized;
            # arbitrary uv sources, build hooks, indexes and workspace config are rejected.
            config = tomllib.loads(read_small(path / "pyproject.toml"))
            values = dependencies(config.get("project", {}).get("dependencies", []))
            expected = tomllib.loads(project_toml(name, meta["python"], values))
            if config != expected:
                raise ValueError("Unsupported pyproject changes; use managed project fields")
            mapping = {canonicalize_name(Requirement(x).name): x for x in values}
            if req.action == "add":
                item = dependencies([req.package])[0]
                mapping[canonicalize_name(Requirement(item).name)] = item
            elif req.action == "remove":
                target = canonicalize_name(Requirement(dependencies([req.package])[0]).name)
                if target not in mapping:
                    raise ValueError("Package not found")
                del mapping[target]
            elif req.package:
                raise ValueError("Unexpected package")
            values = dependencies(list(mapping.values()))
            atomic_write(path / "pyproject.toml", project_toml(name, meta["python"], values))
            meta.update(dependencies=values, status="installing", error=None)
            self.start(meta)
        return self.detail(name)

    def start(self, meta):
        self.save(meta)
        self.active = meta["name"]
        Thread(target=self.install, args=(meta,), daemon=True).start()

    def install(self, meta):
        try:
            self.runner(self.folder(meta["name"]), meta["python"], self.state / (meta["name"] + ".log"))
            path = self.folder(meta["name"])
            lock_sha = file_sha(path / "uv.lock")
            if not lock_sha:
                raise ValueError("uv.lock was not created")
            meta.update(status="ready", error=None,
                        config_sha=hashlib.sha256(read_small(path / "pyproject.toml").encode()).hexdigest(),
                        lock_sha=lock_sha)
        except Exception as exc:
            meta.update(status="failed", error=str(exc)[:500])
        finally:
            with self.lock:
                try:
                    self.save(meta)
                finally:
                    self.active = None

    @staticmethod
    def run_uv(path, version, log):
        # No shell, no user supplied flags, no sdist build or project installation.
        if log.is_symlink() or (path / "uv.lock").is_symlink() or (path / ".venv").is_symlink():
            raise ValueError("Invalid workspace path")
        options = ["--no-config", "--no-sources", "--no-build",
                   "--default-index", "https://pypi.org/simple", "--python", version]
        env = {k: v for k, v in os.environ.items() if not k.startswith(("UV_", "PIP_"))}
        env.update(UV_PYTHON_INSTALL_DIR="/workspace/toolchains", UV_CACHE_DIR="/workspace/cache",
                   UV_NO_PROGRESS="1", UV_COLOR="never")
        with log.open("wb") as stream:
            for args in (["lock", *options], ["sync", "--locked", "--no-dev", "--no-install-project", *options]):
                stream.write(("uv " + " ".join(args) + "\n").encode())
                stream.flush()
                subprocess.run(["uv", *args], cwd=path, env=env, stdout=stream,
                               stderr=subprocess.STDOUT, check=True, timeout=900)


app = FastAPI(title="Local Python project workspace", docs_url=None, redoc_url=None)
projects = None
init_lock = Lock()


def manager():
    global projects
    with init_lock:
        if projects is None:
            projects = Projects(ROOT)
        return projects


@app.get("/projects")
def list_projects():
    return manager().list()


@app.get("/projects/{name}")
def get_project(name: str):
    return manager().detail(name)


@app.post("/projects", status_code=202)
def create_project(body: CreateProject):
    try:
        return manager().create(body)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc


@app.post("/projects/{name}/packages", status_code=202)
def manage_packages(name: str, body: PackageAction):
    try:
        return manager().action(name, body)
    except (ValueError, OSError) as exc:
        raise HTTPException(422, str(exc)) from exc


def file_operation(name, operation, *, write=False):
    workspace = manager()
    try:
        with workspace.lock:
            workspace.load(name)
            if write and workspace.active == name:
                raise HTTPException(409, "Wait for uv installation to finish")
            return operation(workspace.folder(name))
    except FileNotFoundError as exc:
        raise HTTPException(404, "Project file not found") from exc
    except FileExistsError as exc:
        raise HTTPException(409, "Destination already exists") from exc
    except OSError as exc:
        raise HTTPException(422, "File operation rejected; check path and whether directory is empty") from exc


@app.get("/projects/{name}/tree")
def project_tree(name: str):
    return file_operation(name, files.tree)


@app.get("/projects/{name}/file")
def project_file(name: str, path: str):
    return file_operation(name, lambda root: files.read_file(root, path))


@app.put("/projects/{name}/file")
def write_project_file(name: str, body: files.FileWrite):
    return file_operation(name, lambda root: files.save_file(root, body), write=True)


@app.post("/projects/{name}/files")
def modify_project_files(name: str, body: files.FileAction):
    return file_operation(name, lambda root: files.modify(root, body), write=True)
