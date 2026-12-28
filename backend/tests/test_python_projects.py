import json
from pathlib import Path
import threading
import time
import tomllib

import pytest
from fastapi import HTTPException
from app.python_projects import CreateProject, PackageAction, Projects, dependencies


def finish(manager, name):
    until = time.monotonic() + 3
    while manager.active is not None and time.monotonic() < until:
        time.sleep(.01)
    assert manager.active is None
    return manager.detail(name)


def fake_uv(path, version, log, upgrade=None):
    log.write_text("uv lock\nuv sync --locked\n")
    (path / "uv.lock").write_text("version = 1\n")


def test_create_update_persist_and_vscode(tmp_path):
    manager = Projects(tmp_path, fake_uv)
    manager.create(CreateProject(name="technical", python="3.13", dependencies=["numpy", "TA-Lib==0.6.8"]))
    ready = finish(manager, "technical")
    assert ready["status"] == "ready" and ready["locked"]
    assert ready["path"] == str(tmp_path / "technical")
    assert ready["interpreter"].endswith("/technical/.venv/bin/python")
    assert ready["service"] == "python-projects"
    folder = tmp_path / "technical"
    assert (folder / ".python-version").read_text().strip() == "3.13"
    assert (folder / "src/strategy.py").is_file()
    assert json.loads((folder / ".vscode/settings.json").read_text())["python.defaultInterpreterPath"] == "${workspaceFolder}/.venv/bin/python"
    manager.action("technical", PackageAction(action="add", package="backtesting>=0.6,<1"))
    ready = finish(manager, "technical")
    assert "backtesting<1,>=0.6" in ready["dependencies"]
    manager.action("technical", PackageAction(action="remove", package="ta-lib"))
    ready = finish(manager, "technical")
    assert len(ready["dependencies"]) == 2
    assert tomllib.loads(ready["pyproject"])["project"]["requires-python"] == ">=3.13,<3.14"
    assert Projects(tmp_path, fake_uv).detail("technical")["status"] == "ready"
    (folder / "pyproject.toml").write_text(ready["pyproject"].replace('"numpy"', '"numpy==2.2.6"'))
    assert manager.detail("technical")["status"] == "outdated"
    manager.action("technical", PackageAction(action="sync"))
    assert "numpy==2.2.6" in finish(manager, "technical")["dependencies"]


@pytest.mark.parametrize("req", ["--index-url", "../local", "foo @ https://example.com/a.whl", "numpy; python_version < '3.12'"])
def test_disallowed_dependency(req):
    with pytest.raises(ValueError):
        dependencies([req])


def test_queue_and_failed_run(tmp_path):
    release = threading.Event()
    def blocked(*args):
        release.wait(2)
        raise RuntimeError("no compatible wheel")
    manager = Projects(tmp_path, blocked)
    manager.create(CreateProject(name="first"))
    try:
        with pytest.raises(HTTPException) as exc:
            manager.create(CreateProject(name="second"))
        assert exc.value.status_code == 409
    finally:
        release.set()
    assert finish(manager, "first")["status"] == "failed"
    manager.runner = fake_uv
    manager.action("first", PackageAction(action="sync"))
    assert finish(manager, "first")["status"] == "ready"


def test_reject_config_and_paths(tmp_path):
    manager = Projects(tmp_path, fake_uv)
    manager.create(CreateProject(name="first"))
    ready = finish(manager, "first")
    path = tmp_path / "first/pyproject.toml"
    path.write_text(ready["pyproject"] + '\n[tool.uv.sources]\nnumpy = { path = "/tmp" }\n')
    with pytest.raises(ValueError):
        manager.action("first", PackageAction(action="sync"))
    with pytest.raises(HTTPException):
        manager.detail("../first")
    with pytest.raises(HTTPException):
        manager.create(CreateProject(name="first"))


def test_restart_interrupted(tmp_path):
    manager = Projects(tmp_path, fake_uv)
    manager.create(CreateProject(name="interrupted"))
    finish(manager, "interrupted")
    meta = manager.load("interrupted")
    meta["status"] = "installing"
    manager.save(meta)
    assert Projects(tmp_path, fake_uv).detail("interrupted")["status"] == "failed"


def test_dev_group_and_upgrades(tmp_path):
    calls = []

    def builder(path, version, log, upgrade=None):
        calls.append(upgrade)
        fake_uv(path, version, log, upgrade)

    manager = Projects(tmp_path, builder)
    manager.create(CreateProject(name="dev-test", dependencies=["numpy==2.2.6"],
                                 dev_dependencies=["pytest"]))
    ready = finish(manager, "dev-test")
    assert ready["dev_dependencies"] == ["pytest"]
    assert tomllib.loads(ready["pyproject"])["dependency-groups"]["dev"] == ["pytest"]
    manager.action("dev-test", PackageAction(action="add", package="ruff", group="dev"))
    ready = finish(manager, "dev-test")
    assert ready["dependencies"] == ["numpy==2.2.6"]
    assert ready["dev_dependencies"] == ["pytest", "ruff"]
    manager.action("dev-test", PackageAction(action="upgrade", package="pytest", group="dev"))
    finish(manager, "dev-test")
    assert calls[-1] == "pytest"
    manager.action("dev-test", PackageAction(action="upgrade_all"))
    ready = finish(manager, "dev-test")
    assert calls[-1] == "*"
    assert ready["dependencies"] == ["numpy==2.2.6"]
    manager.action("dev-test", PackageAction(action="remove", package="ruff", group="dev"))
    assert finish(manager, "dev-test")["dev_dependencies"] == ["pytest"]
    with pytest.raises(ValueError):
        manager.action("dev-test", PackageAction(action="upgrade", package="unknown"))


def test_upgrades_use_uv_flags(tmp_path, monkeypatch):
    from app import python_projects
    calls = []

    def run(args, **kwargs):
        calls.append(args)

    monkeypatch.setattr(python_projects.subprocess, "run", run)
    Projects.run_uv(tmp_path, "3.12", tmp_path / "log", "numpy")
    assert calls[0][-2:] == ["--upgrade-package", "numpy"]
    assert "--locked" in calls[1] and "--no-dev" not in calls[1]
    calls.clear()
    Projects.run_uv(tmp_path, "3.12", tmp_path / "log", "*")
    assert calls[0][-1] == "--upgrade"
    assert "--upgrade" not in calls[1]


def test_inventory_reads_metadata_and_reports_mismatch(tmp_path):
    from app.python_projects import inspect_environment, project_toml
    (tmp_path / "pyproject.toml").write_text(project_toml("example", "3.12", ["numpy"], ["pytest"]))
    (tmp_path / "uv.lock").write_text("""version = 1
[[package]]
name = "numpy"
version = "2.2.6"
[[package]]
name = "pytest"
version = "8.3.5"
[[package]]
name = "packaging"
version = "25.0"
""")
    site = tmp_path / ".venv/lib/python3.12/site-packages"
    site.mkdir(parents=True)
    (tmp_path / ".venv/pyvenv.cfg").write_text("version_info = 3.12.16\n")
    for package, version in [("numpy", "2.2.5"), ("packaging", "25.0"), ("extra", "1.0")]:
        directory = site / f"{package}-{version}.dist-info"
        directory.mkdir()
        (directory / "METADATA").write_text(f"Name: {package}\nVersion: {version}\n\n")
    result = inspect_environment(tmp_path, {"name":"example","python":"3.12"}, "ready")
    rows = {r["name"]: r for r in result["packages"]}
    assert result["python_version"] == "3.12.16"
    assert result["venv_available"] and not result["consistent"]
    assert rows["numpy"]["status"] == "mismatch"
    assert rows["pytest"]["status"] == "missing" and rows["pytest"]["requirements"] == {"dev":"pytest"}
    assert rows["packaging"]["status"] == "installed" and rows["packaging"]["requirements"] == {}
    assert rows["extra"]["status"] == "unlocked"


def test_dependency_tree_endpoint(tmp_path, monkeypatch):
    from app import python_projects
    from fastapi.testclient import TestClient
    from subprocess import CompletedProcess
    manager = Projects(tmp_path, fake_uv)
    manager.create(CreateProject(name="tree-test"))
    finish(manager, "tree-test")
    monkeypatch.setattr(python_projects, "projects", manager)
    def run(args, **kwargs):
        assert args[:2] == ["uv", "tree"]
        assert "--locked" in args and "--offline" in args
        assert manager.inspecting == "tree-test"
        with pytest.raises(HTTPException):
            manager.action("tree-test", PackageAction(action="sync"))
        return CompletedProcess(args, 0, stdout=b"tree-test v0.1.0", stderr=b"")
    monkeypatch.setattr(python_projects.subprocess, "run", run)
    client = TestClient(python_projects.app)
    assert client.get("/projects/tree-test/dependency-tree").json() == {"tree":"tree-test v0.1.0"}
    assert manager.inspecting is None


def test_external_version_constraint_order_is_accepted(tmp_path):
    from app.python_projects import project_toml
    manager = Projects(tmp_path, fake_uv)
    manager.create(CreateProject(name="specifiers", dependencies=["numpy"]))
    finish(manager, "specifiers")
    file = tmp_path / "specifiers/pyproject.toml"
    file.write_text(project_toml("specifiers", "3.12", ["numpy>=2,<3"], ["pytest>=8,<10"]))
    manager.action("specifiers", PackageAction(action="sync"))
    ready = finish(manager, "specifiers")
    assert ready["dependencies"] == ["numpy<3,>=2"]
    assert ready["dev_dependencies"] == ["pytest<10,>=8"]
    assert "numpy>=2,<3" in ready["pyproject"]  # a sync need not rewrite valid user formatting
