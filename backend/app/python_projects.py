"""Local uv project workspace. No broker, credentials or Docker socket."""
from __future__ import annotations

import json
import hashlib
from email.parser import BytesHeaderParser
import os
from pathlib import Path
import re
import subprocess
from threading import Lock, Thread
import tomllib
from tempfile import TemporaryDirectory
from typing import Literal

from fastapi import FastAPI, HTTPException, Request, Response
from starlette.concurrency import run_in_threadpool
from packaging.requirements import Requirement, InvalidRequirement
from packaging.utils import canonicalize_name
from pydantic import BaseModel, ConfigDict, Field
try:
    from . import python_project_files as files
    from . import project_archive as archives
except ImportError:  # standalone workspace container
    import python_project_files as files
    import project_archive as archives

try:
    from .project_snapshot import CheckProject, ProjectSnapshot, allowed_path, validate_snapshot, validate_lock, MAX_FILES
except ImportError:
    from project_snapshot import CheckProject, ProjectSnapshot, allowed_path, validate_snapshot, validate_lock, MAX_FILES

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
    dev_dependencies: list[str] = Field(default_factory=list, max_length=MAX_PACKAGES)


class PackageAction(BaseModel):
    model_config = ConfigDict(extra="forbid")
    action: Literal["add", "remove", "sync", "upgrade", "upgrade_all"]
    package: str = Field(default="", max_length=180)
    group: Literal["runtime", "dev"] = "runtime"


def dependencies(values):
    """Only public-index requirement names, extras, and version specifiers."""
    result = {}
    if not isinstance(values, list) or len(values) > MAX_PACKAGES:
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


def project_toml(name, version, values, dev=None):
    next_version = f"3.{int(version.split('.')[1])+1}"
    lines = ["[project]", f'name = "{name}"', 'version = "0.1.0"',
             f'requires-python = ">={version},<{next_version}"', "dependencies = ["]
    lines += ["    " + json.dumps(x) + "," for x in values]
    lines += ["]", ""]
    if dev is not None:
        lines += ["[dependency-groups]", "dev = ["]
        lines += ["    " + json.dumps(x) + "," for x in dev]
        lines += ["]", ""]
    return "\n".join(lines + ["[tool.uv]", "package = false", ""])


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


def managed_config(path, name, version):
    config = tomllib.loads(read_small(path / "pyproject.toml"))
    project = config.get("project", {})
    if not isinstance(project, dict):
        raise ValueError("Invalid project metadata")
    values = dependencies(project.get("dependencies", []))
    groups = config.get("dependency-groups", {})
    if not isinstance(groups, dict):
        raise ValueError("Invalid dependency groups")
    dev = dependencies(groups.get("dev", []))
    expected = tomllib.loads(project_toml(name, version, values,
                                          dev if "dependency-groups" in config else None))
    # Other tools, groups, URLs, build hooks etc. must not be silently overwritten.
    normalized = {**config, "project": {**project}}
    if "dependencies" in project:
        normalized["project"]["dependencies"] = values
    if "dependency-groups" in config and "dev" in groups:
        normalized["dependency-groups"] = {**groups, "dev": dev}
    if normalized != expected:
        raise ValueError("Unsupported pyproject changes; use managed project fields")
    return config, values, dev


def uv_options(version):
    if version not in PYTHONS:
        raise ValueError("Unsupported Python version")
    return ["--no-config", "--no-sources", "--no-build",
            "--default-index", "https://pypi.org/simple", "--python", version]


def uv_env():
    env = {k: v for k, v in os.environ.items() if not k.startswith(("UV_", "PIP_"))}
    env.update(UV_PYTHON_INSTALL_DIR="/workspace/toolchains", UV_CACHE_DIR="/workspace/cache",
               UV_NO_PROGRESS="1", UV_COLOR="never", UV_LINK_MODE="copy")
    return env


def installed_inventory(path, version):
    """Read installed wheel metadata without importing or executing a strategy."""
    venv = path / ".venv"
    site = venv / "lib" / ("python" + version) / "site-packages"
    if any(p.is_symlink() or not p.is_dir() for p in (venv, venv / "lib", site.parent, site)):
        return {}, None, False
    info = {}
    for entry in sorted(site.glob("*.dist-info")):
        if len(info) >= 2048:
            raise ValueError("Too many installed packages to inspect")
        metadata = entry / "METADATA"
        if entry.is_symlink() or metadata.is_symlink() or not metadata.is_file():
            continue
        with metadata.open("rb") as stream:
            header = BytesHeaderParser().parsebytes(stream.read(128 * 1024))
        name, installed = header.get("Name"), header.get("Version")
        if name and installed and len(name) <= 180 and len(installed) <= 80:
            info[canonicalize_name(name)] = installed
    patch = None
    try:
        for line in read_small(venv / "pyvenv.cfg").splitlines():
            key, _, value = line.partition("=")
            if key.strip() in ("version", "version_info"):
                patch = value.strip()[:80]
                break
    except (OSError, ValueError):
        pass
    return info, patch, True


def lock_inventory(path, project):
    lock = path / "uv.lock"
    sha = file_sha(lock)
    if not sha:
        return {}, None
    content = tomllib.loads(lock.read_text(encoding="utf-8"))
    locked = {}
    for pkg in content.get("package", []):
        name, version = pkg.get("name"), pkg.get("version")
        if name and version and canonicalize_name(name) != canonicalize_name(project):
            locked.setdefault(canonicalize_name(name), set()).add(version)
    return locked, sha


def inspect_environment(path, meta, project_status):
    config, runtime, dev = managed_config(path, meta["name"], meta["python"])
    installed, patch, available = installed_inventory(path, meta["python"])
    locked, sha = lock_inventory(path, meta["name"])
    declarations = {}
    for group, values in (("runtime", runtime), ("dev", dev)):
        for value in values:
            declarations.setdefault(canonicalize_name(Requirement(value).name), {})[group] = value
    packages = []
    for name in sorted(set(installed) | set(declarations)):
        version = installed.get(name)
        versions = sorted(locked.get(name, set()))
        direct = declarations.get(name, {})
        if version is None:
            state = "missing"
        elif not versions:
            state = "unlocked"
        elif version not in versions:
            state = "mismatch"
        else:
            state = "installed"
        packages.append({"name": name, "version": version, "locked_versions": versions,
                         "requirements": direct, "status": state})
    return {"python_version": patch, "venv_available": available, "lock_sha": sha,
            "project_status": project_status, "packages": packages,
            "consistent": available and bool(sha) and project_status == "ready" and
                          all(p["status"] == "installed" for p in packages)}


class Projects:
    def __init__(self, root, runner=None):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        self.state = self.root / ".manager"
        self.state.mkdir(exist_ok=True)
        self.lock = Lock()
        self.active = None
        self.inspecting = None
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
        return {"dev_dependencies": [], **meta, "path": str(path), "interpreter": str(path / ".venv/bin/python"),
                "service": "python-projects", "pyproject": config, "log": tail,
                "locked": locked}

    def list(self):
        return [self.detail(p.stem) for p in sorted(self.state.glob("*.json"))
                if re.fullmatch(NAME, p.stem)]

    def ensure_idle(self):
        if self.active is not None or self.inspecting is not None:
            raise HTTPException(409, "Another uv operation is in progress")

    def create(self, req):
        values = dependencies(req.dependencies)
        dev = dependencies(req.dev_dependencies)
        with self.lock:
            self.ensure_idle()
            path = self.folder(req.name)
            if path.exists() or (self.state / (req.name + ".json")).exists():
                raise HTTPException(409, "Project already exists")
            path.mkdir()
            (path / "src").mkdir()
            (path / "tests").mkdir()
            (path / ".vscode").mkdir()
            atomic_write(path / "pyproject.toml", project_toml(req.name, req.python, values, dev or None))
            atomic_write(path / ".python-version", req.python + "\n")
            atomic_write(path / ".gitignore", ".venv/\n__pycache__/\n.pytest_cache/\n")
            atomic_write(path / ".vscode/settings.json", json.dumps({
                "python.defaultInterpreterPath": "${workspaceFolder}/.venv/bin/python",
                "python.analysis.extraPaths": ["/opt/zergs-sdk", "${workspaceFolder}/src"]
            }, indent=2))
            atomic_write(path / "src/strategy.py", '"""Strategy entry point; connect an engine after development."""\n')
            atomic_write(path / "README.md", f"# {req.name}\n\nPython {req.python}. Use uv sync --locked.\n")
            meta = {"name": req.name, "python": req.python, "dependencies": values,
                    "dev_dependencies": dev, "status": "installing", "error": None,
                    "last_action": {"action": "create", "package": "", "group": "runtime"}}
            self.start(meta)
        return self.detail(req.name)

    def export_archive(self, name):
        with self.lock:
            self.ensure_idle()
            meta = self.load(name)
            path = self.folder(name)
            if self.detail(name)["status"] != "ready":
                raise ValueError("Synchronize the project before exporting")
            managed_config(path, name, meta["python"])
            raw = archives.pack(path)
            contents = archives.unpack(raw)
            validate_lock(tomllib.loads(contents["uv.lock"].decode()), name)
            if self.detail(name)["status"] != "ready" or files.digest(contents["uv.lock"]) != meta["lock_sha"]:
                raise ValueError("Project environment changed during export")
            return raw

    def import_archive(self, raw):
        contents = archives.unpack(raw)
        config = tomllib.loads(contents["pyproject.toml"].decode())
        project = config.get("project")
        if not isinstance(project, dict):
            raise ValueError("Invalid project metadata")
        name = project.get("name")
        if not isinstance(name, str) or not re.fullmatch(NAME, name):
            raise ValueError("Invalid project name")
        version = next((v for v in PYTHONS if project.get("requires-python") ==
                        f">={v},<3.{int(v.split('.')[1])+1}"), None)
        if not version or (".python-version" in contents and contents[".python-version"].decode().strip() != version):
            raise ValueError("Unsupported Python version")
        validate_lock(tomllib.loads(contents["uv.lock"].decode()), name)
        with self.lock:
            self.ensure_idle()
            path = self.folder(name)
            if path.exists() or (self.state / (name + ".json")).exists():
                raise HTTPException(409, "Project already exists; import never overwrites a project")
            with TemporaryDirectory(dir=self.root, prefix=".import-") as tmp:
                stage = Path(tmp)
                for filename, content in contents.items():
                    target = stage / filename
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_bytes(content)
                _, values, dev = managed_config(stage, name, version)
                atomic_write(stage / ".python-version", version + "\n")
                if not (stage / ".gitignore").exists():
                    atomic_write(stage / ".gitignore", ".venv/\n__pycache__/\n.pytest_cache/\n")
                (stage / ".vscode").mkdir()
                atomic_write(stage / ".vscode/settings.json", json.dumps({
                    "python.defaultInterpreterPath": "${workspaceFolder}/.venv/bin/python",
                    "python.analysis.extraPaths": ["/opt/zergs-sdk", "${workspaceFolder}/src"]
                }, indent=2))
                (stage / "src").mkdir(exist_ok=True)
                (stage / "tests").mkdir(exist_ok=True)
                # Atomic no-overwrite rename into the project registry.
                with files.directory(self.root) as fd:
                    files.rename_no_replace(fd, stage.name, fd, name)
            meta = {"name": name, "python": version, "dependencies": values,
                    "dev_dependencies": dev, "status": "installing", "error": None,
                    "last_action": {"action": "import", "package": "", "group": "runtime"}}
            self.start(meta, "__restore_locked__")
        return self.detail(name)

    def action(self, name, req):
        with self.lock:
            self.ensure_idle()
            meta = self.load(name)
            path = self.folder(name)
            # VS Code changes to supported dependency fields may be synchronized;
            # arbitrary uv sources, build hooks, indexes and workspace config are rejected.
            config, values, dev = managed_config(path, name, meta["python"])
            has_dev = "dependency-groups" in config
            mapping = {canonicalize_name(Requirement(x).name): x for x in values}
            dev_mapping = {canonicalize_name(Requirement(x).name): x for x in dev}
            selected = mapping if req.group == "runtime" else dev_mapping
            upgrade = None
            if req.action == "add":
                item = dependencies([req.package])[0]
                selected[canonicalize_name(Requirement(item).name)] = item
            elif req.action == "remove":
                target = canonicalize_name(Requirement(dependencies([req.package])[0]).name)
                if target not in selected:
                    raise ValueError("Package not found in selected group")
                del selected[target]
            elif req.action == "upgrade":
                target = canonicalize_name(Requirement(dependencies([req.package])[0]).name)
                if target not in selected:
                    raise ValueError("Upgrade requires a declared package")
                upgrade = target
            elif req.package:
                raise ValueError("Unexpected package")
            elif req.action == "upgrade_all":
                upgrade = "*"
            values = dependencies(list(mapping.values()))
            dev = dependencies(list(dev_mapping.values()))
            if req.action in ("add", "remove"):
                atomic_write(path / "pyproject.toml", project_toml(
                    name, meta["python"], values, dev if has_dev or dev else None))
            meta.update(dependencies=values, dev_dependencies=dev, status="installing", error=None,
                        last_action={"action": req.action, "package": req.package, "group": req.group})
            self.start(meta, upgrade)
        return self.detail(name)

    def start(self, meta, upgrade=None):
        self.save(meta)
        self.active = meta["name"]
        Thread(target=self.install, args=(meta, upgrade), daemon=True).start()

    def install(self, meta, upgrade=None):
        try:
            self.runner(self.folder(meta["name"]), meta["python"], self.state / (meta["name"] + ".log"), upgrade)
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
    def run_uv(path, version, log, upgrade=None):
        # No shell, no user supplied flags, no sdist build or project installation.
        if log.is_symlink() or (path / "uv.lock").is_symlink() or (path / ".venv").is_symlink():
            raise ValueError("Invalid workspace path")
        options = uv_options(version)
        env = uv_env()
        lock_args = ["lock", *options]
        if upgrade == "*":
            lock_args.append("--upgrade")
        elif upgrade and upgrade != "__restore_locked__":
            lock_args.extend(["--upgrade-package", upgrade])
        with log.open("wb") as stream:
            sync_args = ["sync", "--locked", "--no-install-project", *options]
            for args in ([sync_args] if upgrade == "__restore_locked__" else [lock_args, sync_args]):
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
            if write and (workspace.active == name or workspace.inspecting == name):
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


@app.get("/projects/{name}/environment")
def project_environment(name: str):
    workspace = manager()
    with workspace.lock:
        if workspace.active == name:
            raise HTTPException(409, "Wait for uv installation to finish")
        try:
            meta = workspace.load(name)
            return inspect_environment(workspace.folder(name), meta, workspace.detail(name)["status"])
        except (ValueError, OSError) as exc:
            raise HTTPException(422, "Unable to inspect environment: " + str(exc)[:300]) from exc


@app.get("/projects/{name}/dependency-tree")
def project_dependency_tree(name: str):
    workspace = manager()
    with workspace.lock:
        workspace.ensure_idle()
        try:
            meta = workspace.load(name)
            path = workspace.folder(name)
            managed_config(path, name, meta["python"])
            if not file_sha(path / "uv.lock"):
                raise ValueError("Synchronize the project first")
        except (ValueError, OSError) as exc:
            raise HTTPException(422, "Unable to inspect dependency tree: " + str(exc)[:300]) from exc
        workspace.inspecting = name
    # Don't hold the state lock during an external process. Mutations
    # receive an immediate 409, instead of timing out and later executing.
    try:
        result = subprocess.run(["uv", "tree", "--locked", "--offline", "--no-python-downloads",
                                 "--depth", "10", *uv_options(meta["python"])],
                                cwd=path, env=uv_env(), capture_output=True, timeout=8, check=True)
        return {"tree": result.stdout.decode("utf-8", "replace")[:65536]}
    except subprocess.CalledProcessError as exc:
        raise HTTPException(422, "uv tree: " + exc.stderr.decode("utf-8", "replace")[-1500:]) from exc
    except (ValueError, OSError, subprocess.TimeoutExpired) as exc:
        raise HTTPException(422, "Unable to inspect dependency tree: " + str(exc)[:300]) from exc
    finally:
        with workspace.lock:
            workspace.inspecting = None


@app.post("/projects/{name}/snapshot")
def snapshot_project(name: str, body: CheckProject):
    workspace = manager()
    with workspace.lock:
        workspace.ensure_idle()
        try:
            meta = workspace.load(name)
            path = workspace.folder(name)
            if workspace.detail(name)["status"] != "ready":
                raise ValueError("Synchronize the project before checking")
            managed_config(path, name, meta["python"])
            result = {}
            # Only managed text paths; no environment, .git, secrets or symlinks.
            listing = files.tree(path)
            if listing["truncated"]:
                raise ValueError("Project file tree exceeds snapshot limits")
            for entry in listing["entries"]:
                filename = entry["path"]
                if entry["kind"] != "file" or not allowed_path(filename) or filename == "uv.lock":
                    continue
                result[filename] = files.read_file(path, filename)["content"]
                if len(result) >= MAX_FILES:
                    raise ValueError("Too many snapshot files")
            lock = path / "uv.lock"
            if lock.is_symlink() or not lock.is_file() or lock.stat().st_size > 1024*1024:
                raise ValueError("Invalid or oversized uv.lock")
            result["uv.lock"] = lock.read_bytes().decode("utf-8")
            snap = ProjectSnapshot(name=name, python=meta["python"], module=body.module,
                                   class_name=body.class_name, engine=body.engine, files=result)
            validate_snapshot(snap)
            # Refuse files modified during the snapshot capture.
            for filename, text in result.items():
                current = lock.read_bytes().decode("utf-8") if filename=="uv.lock" else files.read_file(path, filename)["content"]
                if current != text:
                    raise ValueError("Project changed during snapshot; retry")
            if workspace.detail(name)["status"] != "ready":
                raise ValueError("Project environment changed during snapshot")
            return snap.model_dump()
        except (ValueError, KeyError, TypeError, OSError) as exc:
            raise HTTPException(422, "Snapshot validation: " + str(exc)[:400]) from exc

@app.get("/projects/{name}/archive")
def export_project(name: str):
    try:
        raw = manager().export_archive(name)
        return Response(raw, media_type="application/zip",
                        headers={"Content-Disposition": f'attachment; filename="{name}.zip"'})
    except (ValueError, KeyError, TypeError, AttributeError, OSError, RecursionError) as exc:
        raise HTTPException(422, "Archive export: " + str(exc)[:300]) from exc


@app.post("/projects/import", status_code=202)
async def import_project(request: Request):
    raw = await archives.read_body(request)
    try:
        return await run_in_threadpool(manager().import_archive, raw)
    except (ValueError, KeyError, TypeError, AttributeError, OSError, RecursionError) as exc:
        raise HTTPException(422, "Archive import: " + str(exc)[:300]) from exc
