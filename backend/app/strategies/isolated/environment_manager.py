"""Private Unix-socket build manager. Only fixed build requests are accepted."""
import json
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

    def save(self):
        raw=encode(self.job,MAX_MANAGER_REPLY)
        with NamedTemporaryFile(dir=self.directory,delete=False) as out:
            path=Path(out.name)
            try:
                out.write(raw);out.flush();os.fsync(out.fileno());os.replace(path,self.state_path)
            finally:
                path.unlink(missing_ok=True)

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
                    profile=PythonEnvironment.model_validate_json(path.read_bytes())
                    approved={p.image_id for p in read_registry(self.directory/REGISTRY_NAME,owner=os.getuid())}
                    if profile.image_id not in approved:
                        raise ValueError("Environment missing from registry")
                    self.finish("completed",image_id=profile.image_id)
                except (OSError,ValueError):
                    self.finish("failed","Builder did not publish an approved environment")
            else:
                self.finish("failed","Environment build failed; see python-controller logs")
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
        else:
            raise ValueError("Invalid environment manager request")
    except (BacktestCancelled,EOFError,OSError):
        return
    except ManagerConflict as exc:
        reply={"error":str(exc),"status":409}
    except (SandboxError,ValueError):
        reply={"error":"Invalid environment build request","status":422}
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
