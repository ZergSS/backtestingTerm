from io import BytesIO
from zipfile import ZipFile, ZipInfo
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient
from app import python_projects
from app.project_archive import unpack
from app.python_projects import CreateProject, Projects
from test_python_projects import finish

LOCK = b'version = 1\n[[package]]\nname = "demo"\nversion = "0.1.0"\nsource = { virtual = "." }\n'


def fake_uv(path, version, log, upgrade=None):
    if upgrade == "__restore_locked__":
        assert (path / "uv.lock").read_bytes() == LOCK
    else:
        (path / "uv.lock").write_bytes(LOCK)


def test_archive_roundtrip(tmp_path, monkeypatch):
    source = Projects(tmp_path/"source", fake_uv)
    source.create(CreateProject(name="demo"))
    finish(source,"demo")
    path = source.folder("demo")
    (path/"src/strategy.py").write_bytes(b"# test\r\n")
    (path/".env").write_text("secret")
    (path/".venv").mkdir()
    (path/".venv/private.py").write_text("secret")
    (path/"src/link.py").symlink_to(path/".env")
    monkeypatch.setattr(python_projects,"projects",source)
    client = TestClient(python_projects.app)
    response = client.get("/projects/demo/archive")
    assert response.status_code == 200,response.text[:300] if response.status_code!=200 else ""
    raw = response.content
    content = unpack(raw)
    assert content["uv.lock"] == LOCK
    assert content["src/strategy.py"] == b"# test\r\n"
    assert not any(name.startswith((".venv", ".env", ".vscode")) or name.endswith("link.py") for name in content)
    target = Projects(tmp_path/"target", fake_uv)
    monkeypatch.setattr(python_projects,"projects",target)
    response = client.post("/projects/import",content=raw,headers={"Content-Type":"application/zip"})
    assert response.status_code == 202,response.text
    assert finish(target,"demo")["status"] == "ready"
    assert (target.folder("demo")/"uv.lock").read_bytes() == LOCK
    assert (target.folder("demo")/".vscode/settings.json").is_file()
    assert client.post("/projects/import",content=raw,headers={"Content-Type":"application/zip"}).status_code == 409
    assert client.post("/projects/import",content=raw).status_code == 415


@pytest.mark.parametrize("filename", ["../escape.py", "/root.py", "src/../../bad.py", "src/CON.py", ".env", ".venv/x.py", "src\\escape.py", "src/secret.py."])
def test_invalid_paths(filename):
    buf = BytesIO()
    with ZipFile(buf,"w") as archive:
        archive.writestr(filename, "bad")
    with pytest.raises((ValueError, python_projects.HTTPException)):
        unpack(buf.getvalue())


def test_duplicate_and_symlink():
    buf = BytesIO()
    with ZipFile(buf,"w") as archive:
        archive.writestr("src/Test.py","a")
        archive.writestr("src/test.py","b")
    with pytest.raises(ValueError,match="Conflicting"):
        unpack(buf.getvalue())
    buf = BytesIO()
    with ZipFile(buf,"w") as archive:
        info=ZipInfo("src/link.py")
        info.external_attr=0o120777<<16
        archive.writestr(info,"/etc/passwd")
    with pytest.raises(ValueError,match="links"):
        unpack(buf.getvalue())


def test_import_uses_locked_sync_only(tmp_path):
    with patch("app.python_projects.subprocess.run") as run:
        Projects.run_uv(tmp_path,"3.12",tmp_path/"log","__restore_locked__")
    assert run.call_count == 1
    assert run.call_args.args[0][:3] == ["uv","sync","--locked"]
