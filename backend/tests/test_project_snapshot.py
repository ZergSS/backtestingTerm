import json
from pathlib import Path
from unittest.mock import Mock, patch

import pytest
from app.project_snapshot import ProjectSnapshot, canonical, validate_snapshot, read_snapshot, strategy_wrapper
from app.python_projects import project_toml
from app.strategies.isolated.project_build import base_dockerfile, dockerfile, ENTRY, CHECK, TEST, read_record, save_record
from app.strategies.isolated.environment_manager import BuildManager, ManagerConflict
from app.strategies.isolated.environment_registry import PythonEnvironment
from app.strategies.models import PythonDraft


def fixture():
    lock = '''version = 1
revision = 3
requires-python = ">=3.12,<3.13"
[[package]]
name = "demo"
version = "0.1.0"
source = { virtual = "." }
'''
    return ProjectSnapshot(name="demo",python="3.12",module="strategy",class_name="MyStrategy",files={
        "pyproject.toml":project_toml("demo","3.12",[]),"uv.lock":lock,
        "src/strategy.py":"from app.strategies.sdk import SignalStrategy\nclass MyStrategy(SignalStrategy):\n    pass\n",
        "src/signals.py":"def signal(): return True\n","tests/test_signals.py":"def test_signal(): assert True\n"})


def test_snapshot_identity_and_tamper(tmp_path):
    snap=fixture()
    sha=validate_snapshot(snap)
    dest=tmp_path/"snap.json"
    dest.write_bytes(canonical(snap))
    assert read_snapshot(dest,sha)==snap
    dest.write_bytes(canonical(snap)+b" ")
    with pytest.raises(ValueError):
        read_snapshot(dest,sha)
    changed=snap.model_copy(update={"files":{**snap.files,"src/signals.py":"def signal(): return False\n"}})
    assert validate_snapshot(changed)!=sha


@pytest.mark.parametrize("filename",["../secret.py",".venv/lib/x.py","/tmp/x.py","src/../../x.py","src/.env","tests/.git/config.py"])
def test_snapshot_path_rejection(filename):
    snap=fixture()
    snap.files[filename]="x"
    with pytest.raises(ValueError):
        validate_snapshot(snap)


def test_snapshot_rejects_nonpypi_and_build_hooks():
    snap=fixture()
    snap.files["uv.lock"]+='\n[[package]]\nname="bad"\nversion="1"\nsource={git="https://evil.example/x"}\n'
    with pytest.raises(ValueError):
        validate_snapshot(snap)
    snap=fixture()
    snap.files["pyproject.toml"]+='\n[build-system]\nrequires=[]\nbuild-backend="evil"\n'
    with pytest.raises(ValueError):
        validate_snapshot(snap)


def test_docker_recipe_only_copies_source_after_sync():
    base="zergs-project-base:"+"a"*64
    runtime=dockerfile(base,False)
    dev=dockerfile(base,True)
    assert "--no-dev" in runtime and "--no-dev" not in dev
    assert runtime.index("RUN uv sync")<runtime.index("COPY project/ ./")
    assert "--locked" in runtime and "--no-build" in runtime and "--no-install-project" in runtime
    assert "pytest" not in runtime.split("ENTRYPOINT")[0]
    assert "USER 65532:65532" in runtime
    assert "FROM python:3.13-slim" in base_dockerfile("zergs-strategy-base:"+"a"*64,"3.13")
    for code in (ENTRY,CHECK,TEST):
        compile(code,"<trusted>", "exec")
    assert ENTRY.index("check_isolation()")<ENTRY.index("sys.path.insert")


def test_manager_fixed_project_jobs_and_approval(tmp_path):
    manager=BuildManager(tmp_path)
    snap=fixture()
    snap.files["pyproject.toml"]=project_toml("demo","3.12",[],["pytest"])
    snap.files["uv.lock"]+='\n[[package]]\nname="pytest"\nversion="8.3.5"\nsource={registry="https://pypi.org/simple"}\n'
    process=Mock()
    process.poll.return_value=None
    with patch("app.strategies.isolated.environment_manager.subprocess.Popen",return_value=process) as launch:
        job=manager.start_project("demo","check",snap.model_dump())
        assert job["status"]=="building"
        sha=job["snapshot"]
        assert read_snapshot(tmp_path/("project-snapshot-"+sha+".json"),sha)==snap
        assert launch.call_args.args[0][2]=="app.strategies.isolated.project_build"
        with pytest.raises(ManagerConflict):
            manager.start_project("demo","test",sha)
    record={"name":"demo","snapshot":sha,"image_id":"sha256:"+"a"*64,"base_image_id":"sha256:"+"b"*64,
            "runtime_base":"sha256:"+"c"*64,"python":"3.12","module":"strategy","class_name":"MyStrategy",
            "checked":True,"tested":False,"created_at":"2026-12-29T00:00:00+00:00"}
    save_record(tmp_path,record)
    (Path(manager.temp.name)/"result.json").write_text(json.dumps(record))
    process.poll.return_value=0
    process.returncode=0
    assert manager.poll()["status"]=="completed"
    with pytest.raises(ValueError):
        manager.approve("demo",sha)
    process=Mock();process.poll.return_value=None
    with patch("app.strategies.isolated.environment_manager.subprocess.Popen",return_value=process):
        manager.start_project("demo","test",sha)
    record["tested"]=True
    save_record(tmp_path,record)
    (Path(manager.temp.name)/"result.json").write_text(json.dumps(record))
    process.poll.return_value=0;process.returncode=0
    assert manager.poll()["status"]=="completed"
    with patch("app.strategies.isolated.environment_manager.approve_project",return_value=record):
        assert manager.approve("demo",sha)==record
    assert BuildManager(tmp_path).project_status("demo")["phase"]=="test"


def test_project_draft_requires_immutable_wrapper():
    sha=validate_snapshot(fixture())
    draft=PythonDraft(kind="python",name="demo",source=strategy_wrapper("strategy","MyStrategy"),
                      environment_image="sha256:"+"a"*64,project_snapshot=sha,
                      project_module="strategy",project_class="MyStrategy")
    assert draft.project_snapshot==sha
    with pytest.raises(ValueError):
        PythonDraft.model_validate({**draft.model_dump(),"source":"pass"})
    profile=PythonEnvironment(name="demo",image_id="sha256:"+"a"*64,base_image_id="sha256:"+"b"*64,
        requirements=[],imports=[],packages={},created_at="2026-12-29",project_sha=sha,
        python_version="3.12",project_module="strategy",project_class="MyStrategy")
    assert profile.project_sha==sha


def test_workspace_snapshot_api(tmp_path, monkeypatch):
    from app import python_projects
    from fastapi.testclient import TestClient
    import time
    snap=fixture()
    def fake_uv(path, version, log, upgrade=None):
        (path/"uv.lock").write_text(snap.files["uv.lock"])
    manager=python_projects.Projects(tmp_path,fake_uv)
    manager.create(python_projects.CreateProject(name="demo"))
    deadline=time.monotonic()+3
    while manager.active is not None and time.monotonic()<deadline:
        time.sleep(.01)
    assert manager.active is None
    root=tmp_path/"demo"
    (root/"src/strategy.py").write_text(snap.files["src/strategy.py"])
    (root/"src/signals.py").write_text(snap.files["src/signals.py"])
    (root/"tests/test_signals.py").write_text(snap.files["tests/test_signals.py"])
    (root/".env").write_text("SECRET=do-not-export")
    monkeypatch.setattr(python_projects,"projects",manager)
    client=TestClient(python_projects.app)
    response=client.post("/projects/demo/snapshot",json={"module":"strategy","class_name":"MyStrategy"})
    assert response.status_code==200,response.text
    result=ProjectSnapshot.model_validate(response.json())
    assert result.files==snap.files
    assert ".env" not in result.files
    assert validate_snapshot(result)==validate_snapshot(snap)


def test_missing_pytest_rejected_before_builder(tmp_path):
    manager=BuildManager(tmp_path)
    snap=fixture()
    sha=validate_snapshot(snap)
    (tmp_path/("project-snapshot-"+sha+".json")).write_bytes(canonical(snap))
    save_record(tmp_path,{"name":"demo","snapshot":sha,"image_id":"sha256:"+"a"*64,
                         "base_image_id":"sha256:"+"b"*64,"runtime_base":"sha256:"+"c"*64,
                         "python":"3.12","module":"strategy","class_name":"MyStrategy",
                         "checked":True,"tested":False,"created_at":"2026-12-29T00:00:00+00:00"})
    with patch("app.strategies.isolated.environment_manager.subprocess.Popen") as launch:
        with pytest.raises(ValueError,match="pytest"):
            manager.start_project("demo","test",sha)
        launch.assert_not_called()
