"""Restore an acceptance ZIP with real uv into a disposable workspace."""
import argparse
from hashlib import sha256
from pathlib import Path
import re
from tempfile import TemporaryDirectory
from time import monotonic, sleep
from urllib.request import build_opener, ProxyHandler

try:
    from .project_archive import MAX_ARCHIVE, unpack
    from .python_projects import Projects, inspect_environment
except ImportError:  # standalone python-projects container
    from project_archive import MAX_ARCHIVE, unpack
    from python_projects import Projects, inspect_environment


def restore(raw, name, *, root, runner=None):
    original=unpack(raw)
    workspace=Projects(root,runner=runner)
    started=workspace.import_archive(raw)
    if started["name"]!=name:
        raise RuntimeError("Archive project identity mismatch")
    deadline=monotonic()+960  # uv subprocess has a 900s hard timeout
    while workspace.active is not None and monotonic()<deadline:
        sleep(.2)
    if workspace.active is not None:
        raise TimeoutError("Restore did not complete")
    detail=workspace.detail(name)
    if detail["status"]!="ready":
        raise RuntimeError(f"Restore failed: {detail['error']}\n{detail['log'][-3000:]}")
    path=workspace.folder(name)
    lock_sha=sha256(original["uv.lock"]).hexdigest()
    if detail["lock_sha"]!=lock_sha:
        raise RuntimeError("Restored lock differs")
    for filename,content in original.items():
        if (path/filename).read_bytes()!=content:
            raise RuntimeError("Restored source differs: "+filename)
    if not (path/".vscode/settings.json").is_file():
        raise RuntimeError("VS Code configuration missing")
    inventory=inspect_environment(path,workspace.load(name),detail["status"])
    if runner is None:
        installed={p["name"]:p for p in inventory["packages"]}
        if not all(installed.get(p,{}).get("status")=="installed" for p in ("backtesting","pytest")):
            raise RuntimeError("Restored Runtime or Dev dependency missing")
    return lock_sha


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("name",help="Acceptance project name printed by the API smoke")
    args=parser.parse_args()
    if not re.fullmatch(r"acceptance-v090-[a-f0-9]{8}",args.name):
        parser.error("Use an acceptance-v090-* project, never a regular user project")
    opener=build_opener(ProxyHandler({}))
    with opener.open(f"http://127.0.0.1:8000/projects/{args.name}/archive",timeout=30) as response:
        raw=response.read(MAX_ARCHIVE+1)
    with TemporaryDirectory(prefix="zergs-archive-acceptance-") as root:
        lock_sha=restore(raw,args.name,root=Path(root))
        print(f"PASS: ZIP restored with uv sync --locked, exact files and lock {lock_sha}",flush=True)
    print("PASS: disposable workspace removed; original project unchanged",flush=True)


if __name__=="__main__":
    main()
