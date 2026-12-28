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


def fake_uv(path, version, log):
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
