from pathlib import Path
import pytest
from fastapi import HTTPException
from app.python_project_files import FileAction, FileWrite, tree, read_file, save_file, modify, MAX_BYTES


def test_file_lifecycle(tmp_path):
    modify(tmp_path, FileAction(action="mkdir", path="src"))
    modify(tmp_path, FileAction(action="create", path="src/signals.py"))
    original = read_file(tmp_path, "src/signals.py")
    saved = save_file(tmp_path, FileWrite(path="src/signals.py", content="def signal():\n    return 'лонг'\n", revision=original["revision"]))
    assert saved["revision"] != original["revision"]
    assert read_file(tmp_path, "src/signals.py") == saved
    assert {e["path"] for e in tree(tmp_path)["entries"]} == {"src", "src/signals.py"}
    modify(tmp_path, FileAction(action="rename", path="src/signals.py", target="src/rules.py", revision=saved["revision"]))
    assert read_file(tmp_path, "src/rules.py")["content"] == saved["content"]
    modify(tmp_path, FileAction(action="delete", path="src/rules.py", revision=saved["revision"]))
    modify(tmp_path, FileAction(action="delete", path="src"))
    assert not tree(tmp_path)["entries"]


def test_external_edit_conflict(tmp_path):
    path = tmp_path / "strategy.py"
    path.write_text("a = 1\n")
    stale = read_file(tmp_path, "strategy.py")
    path.write_text("a = 2\n")
    with pytest.raises(HTTPException) as exc:
        save_file(tmp_path, FileWrite(path="strategy.py", revision=stale["revision"], content="a = 3\n"))
    assert exc.value.status_code == 409
    assert path.read_text() == "a = 2\n"
    with pytest.raises(HTTPException) as exc:
        modify(tmp_path, FileAction(action="delete", path="strategy.py", revision=stale["revision"]))
    assert exc.value.status_code == 409
    assert path.exists()


@pytest.mark.parametrize("path", ["../secret.py", "/etc/passwd", "src/../../secret.py", ".venv/bin/python", ".git/config", ".env", "src\\secret.py", "src//x.py"])
def test_no_traversal(tmp_path, path):
    with pytest.raises(HTTPException):
        read_file(tmp_path, path)


def test_links_binary_size_managed(tmp_path):
    outside = tmp_path.parent / "outside-test.py"
    outside.write_text("secret")
    (tmp_path / "linked.py").symlink_to(outside)
    (tmp_path / "directory").symlink_to(tmp_path.parent, target_is_directory=True)
    (tmp_path / "uv.lock").write_text("version = 1")
    (tmp_path / "pyproject.toml").write_text("[project]")
    (tmp_path / "large.py").write_bytes(b"a" * (MAX_BYTES + 1))
    (tmp_path / "binary.py").write_bytes(b"\x00")
    (tmp_path / ".venv").mkdir()
    (tmp_path / ".venv/secret.py").write_text("hidden")
    with pytest.raises(OSError):
        read_file(tmp_path, "linked.py")
    with pytest.raises(OSError):
        read_file(tmp_path, "directory/outside-test.py")
    for path in ["large.py", "binary.py"]:
        with pytest.raises(HTTPException):
            read_file(tmp_path, path)
    assert read_file(tmp_path, "uv.lock")["read_only"]
    with pytest.raises(HTTPException):
        modify(tmp_path, FileAction(action="delete", path="pyproject.toml"))
    assert {e["path"] for e in tree(tmp_path)["entries"]} == {"uv.lock", "pyproject.toml", "large.py", "binary.py"}
    assert outside.read_text() == "secret"


def test_no_overwrites_or_recursive_delete(tmp_path):
    (tmp_path / "src").mkdir()
    (tmp_path / "src/a.py").write_text("a")
    (tmp_path / "src/b.py").write_text("b")
    original = read_file(tmp_path, "src/a.py")
    with pytest.raises(HTTPException) as exc:
        modify(tmp_path, FileAction(action="rename", path="src/a.py", target="src/b.py", revision=original["revision"]))
    assert exc.value.status_code == 409
    with pytest.raises(OSError):
        modify(tmp_path, FileAction(action="delete", path="src"))
    assert (tmp_path / "src/a.py").read_text() == "a"
    assert (tmp_path / "src/b.py").read_text() == "b"


def test_api_routes(tmp_path, monkeypatch):
    from app import python_projects
    from fastapi.testclient import TestClient
    workspace = python_projects.Projects(tmp_path)
    (tmp_path / "one").mkdir()
    (tmp_path / "one/a.py").write_text("a")
    workspace.save({"name": "one", "status": "ready", "python": "3.12", "dependencies": []})
    monkeypatch.setattr(python_projects, "projects", workspace)
    client = TestClient(python_projects.app)
    assert client.get("/projects/one/tree").status_code == 200
    data = client.get("/projects/one/file", params={"path":"a.py"}).json()
    assert client.put("/projects/one/file", json={"path":"a.py","revision":data["revision"],"content":"b"}).status_code == 200
    assert client.put("/projects/one/file", json={"path":"a.py","revision":data["revision"],"content":"c"}).status_code == 409
    workspace.active = "one"
    assert client.post("/projects/one/files", json={"path":"b.py","action":"create"}).status_code == 409
