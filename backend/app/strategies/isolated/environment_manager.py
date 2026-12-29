"""Private Unix-socket build manager. Only fixed build requests are accepted."""
import json
import tomllib
import logging
import os
from pathlib import Path
import signal
import socket
import subprocess
import sys
from tempfile import TemporaryDirectory,NamedTemporaryFile
from time import monotonic
from uuid import uuid4

from app.strategies.isolated.broker import SocketLines,_socket_owner
from app.strategies.isolated.environment_registry import (
    PythonEnvironment,REGISTRY_NAME,normalize_requirements,normalize_imports,read_registry,
)
from app.strategies.isolated.manager_protocol import (
    EnvironmentBuildRequest,MAX_MANAGER_REQUEST,MAX_MANAGER_REPLY,
)
from app.strategies.isolated.protocol import SandboxError,decode,encode
from app.backtest.runner import BacktestCancelled
from app.project_snapshot import ProjectSnapshot,canonical,validate_snapshot,read_snapshot,SHA,NAME
from app.strategies.isolated.project_build import read_record,approve_project
import re

log=logging.getLogger(__name__)


class ManagerConflict(Exception):
    pass


class BuildManager:
    """One build subprocess at a time; no arbitrary commands or source."""
    def __init__(self,directory):
        self.directory=Path(directory)
        self.state_path=self.directory/"build-job.json"
        self.process=None
        self.temp=None
        self.job=None
        if self.state_path.exists():
            try:
                raw=self.state_path.read_bytes()
                if len(raw)<=MAX_MANAGER_REPLY:
                    self.job=json.loads(raw)
                if self.job and self.job.get("status")=="building":
                    self.job.update(status="failed",error="Controller restarted during build")
                    self.save()
            except (OSError,ValueError,TypeError):
                self.job=None

    def _write(self,target,raw):
        with NamedTemporaryFile(dir=self.directory,delete=False) as out:
            path=Path(out.name)
            try:
                out.write(raw);out.flush();os.fsync(out.fileno());os.replace(path,target)
            finally:
                path.unlink(missing_ok=True)

    def save(self):
        raw=encode(self.job,MAX_MANAGER_REPLY)
        self._write(self.state_path,raw)
        if self.job.get("kind")=="project":
            self._write(self.directory/("project-job-"+self.job["name"]+".json"),raw)

    def project_status(self,name):
        if not re.fullmatch(NAME,name):
            raise ValueError("Invalid project name")
        self.poll()
        path=self.directory/("project-job-"+name+".json")
        if not path.exists():
            return None
        job=json.loads(path.read_bytes())
        log_path=self.directory/("project-log-"+job["id"]+".txt")
        tail=""
        if log_path.is_file():
            with log_path.open("rb") as stream:
                stream.seek(max(0,log_path.stat().st_size-6000))
                tail=stream.read(6000).decode("utf-8","replace")
                tail="".join(ch if ch in "\n\t" or ord(ch)>=32 else "?" for ch in tail)
        return {**job,"log":tail}

    def start_project(self,name,phase,snapshot):
        self.poll()
        if self.process is not None:
            raise ManagerConflict("An environment or project build is already running")
        if not re.fullmatch(NAME,name):
            raise ValueError("Invalid project name")
        if phase=="check":
            snap=ProjectSnapshot.model_validate(snapshot)
            if snap.name!=name:
                raise ValueError("Project identity mismatch")
            digest=validate_snapshot(snap)
            module,class_name=snap.module,snap.class_name
            path=self.directory/("project-snapshot-"+digest+".json")
            if not path.exists() and len(list(self.directory.glob("project-snapshot-*.json")))>=100:
                raise ValueError("Project snapshot registry full")
            self._write(path,canonical(snap))
        elif phase=="test":
            digest=snapshot
            if not isinstance(digest,str) or not re.fullmatch(SHA,digest):
                raise ValueError("Invalid snapshot ID")
            record=read_record(self.directory,digest)
            if record["name"]!=name or not record.get("checked"):
                raise ValueError("Check this project first")
            snap = read_snapshot(self.directory/("project-snapshot-"+digest+".json"), digest)
            lock = tomllib.loads(snap.files["uv.lock"])
            if not any(pkg.get("name") == "pytest" for pkg in lock["package"]):
                raise ValueError("pytest отсутствует в снимке проекта. Добавьте pytest в Dev, синхронизируйте uv и повторите проверку проекта.")
            module,class_name=record["module"],record["class_name"]
        else:
            raise ValueError("Invalid project operation")
        self.temp=TemporaryDirectory(prefix="zergs-project-manager-")
        self.job={"id":uuid4().hex,"name":name,"kind":"project","phase":phase,
                  "snapshot":digest,"engine":snap.engine,"module":module,"class_name":class_name,"status":"building","image_id":None,"error":None}
        self.save()
        args=[sys.executable,"-m","app.strategies.isolated.project_build","--directory",str(self.directory),
              "--snapshot",digest,"--action",phase,"--result-file",str(Path(self.temp.name)/"result.json")]
        try:
            with (self.directory/("project-log-"+self.job["id"]+".txt")).open("wb") as stream:
                self.process=subprocess.Popen(args,start_new_session=True,stdout=stream,stderr=subprocess.STDOUT)
        except OSError:
            self.finish("failed","Cannot start project build")
        return self.job

    def approve(self,name,digest):
        self.poll()
        if self.process is not None:
            raise ManagerConflict("A build is running")
        job=self.project_status(name)
        if not job or job.get("snapshot")!=digest or job.get("phase")!="test" or job.get("status")!="completed":
            raise ValueError("Run successful tests for this snapshot first")
        record=read_record(self.directory,digest)
        if record["name"]!=name:
            raise ValueError("Project identity mismatch")
        return approve_project(self.directory,digest)

    def start(self,request:EnvironmentBuildRequest):
        self.poll()
        if self.process is not None:
            raise ManagerConflict("An environment build is already running")
        self.temp=TemporaryDirectory(prefix="zergs-manager-")
        path=Path(self.temp.name)
        args=[sys.executable,"-m","app.strategies.isolated.environments",
              "--directory",str(self.directory),"build","--name",request.name,
              "--result-file",str(path/"result.json")]
        if request.preset:
            args+=["--preset",request.preset]
        else:
            req=path/"requirements.txt"
            req.write_text("\n".join(normalize_requirements(request.requirements))+"\n")
            args+=["--requirements",str(req)]
            for module in normalize_imports(request.imports):
                args+=["--import",module]
        self.job={"id":uuid4().hex,"name":request.name,"status":"building",
                  "image_id":None,"error":None}
        self.save()
        try:
            self.process=subprocess.Popen(args,start_new_session=True)
        except OSError:
            self.finish("failed","Cannot start environment builder")
        return self.job

    def finish(self,status,error=None,image_id=None):
        self.process=None
        if self.temp:
            self.temp.cleanup()
            self.temp=None
        self.job.update(status=status,error=error,image_id=image_id)
        self.save()

    def poll(self):
        if self.process is not None and self.process.poll() is not None:
            if self.process.returncode==0:
                try:
                    path=Path(self.temp.name)/"result.json"
                    if self.job.get("kind")=="project":
                        record=json.loads(path.read_bytes())
                        authoritative=read_record(self.directory,self.job["snapshot"])
                        if record!=authoritative or record["name"]!=self.job["name"] or record.get("engine","sdk")!=self.job.get("engine","sdk") or not record.get("checked") or (self.job["phase"]=="test" and not record.get("tested")):
                            raise ValueError("Project result mismatch")
                        self.finish("completed",image_id=record["image_id"])
                        return self.job
                    profile=PythonEnvironment.model_validate_json(path.read_bytes())
                    approved={p.image_id for p in read_registry(self.directory/REGISTRY_NAME,owner=os.getuid())}
                    if profile.image_id not in approved:
                        raise ValueError("Environment missing from registry")
                    self.finish("completed",image_id=profile.image_id)
                except (OSError,ValueError,TypeError,KeyError):
                    self.finish("failed","Builder did not publish an approved environment")
            else:
                self.finish("failed","Project build/check failed; see job log" if self.job.get("kind")=="project" else "Environment build failed; see python-controller logs")
        return self.job

    def stop(self):
        self.poll()
        if self.process is None:
            return
        try:
            os.killpg(self.process.pid,signal.SIGTERM)
        except ProcessLookupError:
            pass
        try:
            self.process.wait(timeout=25)
        except subprocess.TimeoutExpired:
            try: os.killpg(self.process.pid,signal.SIGKILL)
            except ProcessLookupError: pass
            self.process.wait(timeout=5)
        self.finish("failed","Controller stopped during build")


def handle(sock,manager,stopping):
    lines=SocketLines(sock,stopping.is_set)
    deadline=monotonic()+5
    try:
        req=decode(lines.read(MAX_MANAGER_REQUEST,deadline),MAX_MANAGER_REQUEST)
        if req=={"op":"status"}:
            reply={"job":manager.poll()}
        elif set(req)=={"op","request"} and req["op"]=="build":
            request=EnvironmentBuildRequest.model_validate(req["request"])
            reply={"job":manager.start(request)}
        elif set(req)=={"op","name","snapshot"} and req["op"] in ("project_check","project_test"):
            reply={"job":manager.start_project(req["name"],req["op"].removeprefix("project_"),req["snapshot"])}
        elif set(req)=={"op","name"} and req["op"]=="project_status":
            reply={"job":manager.project_status(req["name"])}
        elif set(req)=={"op","name","snapshot"} and req["op"]=="project_approve":
            reply={"job":manager.approve(req["name"],req["snapshot"])}
        else:
            raise ValueError("Invalid environment manager request")
    except (BacktestCancelled,EOFError,OSError):
        return
    except ManagerConflict as exc:
        reply={"error":str(exc),"status":409}
    except (SandboxError,ValueError,TypeError,KeyError) as exc:
        reply={"error":str(exc)[:800] or "Invalid manager request","status":422}
    try:
        lines.write(encode(reply,MAX_MANAGER_REPLY),deadline)
    except (OSError,EOFError,BacktestCancelled,SandboxError):
        pass


def serve_manager(path,stopping):
    path=Path(path)
    manager=BuildManager(path.parent)
    try:
        with _socket_owner(path):
            with socket.socket(socket.AF_UNIX,socket.SOCK_STREAM) as listener:
                listener.bind(str(path))
                try:
                    path.chmod(0o600);listener.listen(4);listener.settimeout(.2)
                    while not stopping.is_set():
                        manager.poll()
                        try: sock,_=listener.accept()
                        except TimeoutError: continue
                        with sock: handle(sock,manager,stopping)
                finally:
                    path.unlink(missing_ok=True)
    finally:
        manager.stop()
