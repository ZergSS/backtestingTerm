"""Trusted snapshot builder and bounded, offline project validation/test execution."""
import argparse
from datetime import UTC, datetime
import json
import inspect
import os
from pathlib import Path
import re
import selectors
import signal
import subprocess
from tempfile import TemporaryDirectory, NamedTemporaryFile
from time import monotonic
from uuid import uuid4

from app.project_snapshot import read_snapshot, SHA
from app.strategies.isolated.environments import inspect_image, publish
from app.strategies.isolated.environment_registry import PythonEnvironment, IMAGE_PATTERN
from app.strategies.isolated.transport import DEFAULT_IMAGE, container_args, _docker
from app.strategies.isolated.worker import check_isolation

# System Python contains the SDK's own Pydantic; project dependencies are in a
# separate venv. No project installation/build hooks or source execution at build time.
# Trusted stdlib guard runs before the user wheel path is exposed.
BOOT = (
    "import sys,os,socket\nfrom pathlib import Path\nSandboxError=RuntimeError\n"
    + inspect.getsource(check_isolation) + "\ncheck_isolation()\n"
    + "sys.path.insert(0,'/opt/project/.venv/lib/python'+str(sys.version_info.major)+'.'+str(sys.version_info.minor)+'/site-packages')\n"
    + "sys.path.insert(0,'/opt/runner')\nsys.path.extend(['/opt/project/src','/opt/project'])\n"
)
ENTRY = BOOT + "from app.strategies.isolated.worker import main\nmain()"
CHECK = BOOT + """
from pathlib import Path
from importlib import import_module
engine=sys.argv[3] if len(sys.argv)>3 else 'sdk'
if engine=='backtesting':
    from app.strategies.isolated.native_worker import strategy_base
    StrategyBase=strategy_base()
else:
    from app.strategies.sdk import SignalStrategy as StrategyBase
root=Path('/opt/project')
for file in root.glob('*.py'):
    compile(file.read_text(encoding='utf-8'),str(file),'exec')
for folder in ('src','tests'):
    for file in (root/folder).rglob('*.py'):
        compile(file.read_text(encoding='utf-8'),str(file),'exec')
module=import_module(sys.argv[1])
origin=Path(module.__file__).resolve()
assert origin.is_relative_to(root) and '.venv' not in origin.parts, 'Entry module must belong to snapshot'
cls=getattr(module,sys.argv[2])
assert isinstance(cls,type) and cls is not StrategyBase and issubclass(cls,StrategyBase), 'Expected selected engine Strategy subclass'
assert cls.__module__==module.__name__, 'Declare the selected class in the entry module'
print('PASS: Python syntax and engine entry point',sys.argv[1],sys.argv[2])
"""
TEST = BOOT + """
import os,runpy
os.environ['PYTEST_DISABLE_PLUGIN_AUTOLOAD']='1'
os.chdir('/opt/project')
sys.argv=['pytest','-q','-p','no:cacheprovider','--basetemp=/tmp/pytest','tests']
runpy.run_module('pytest',run_name='__main__')
"""


def base_dockerfile(base_tag, python):
    if not re.fullmatch(r"zergs-strategy-base:[a-f0-9]{64}", base_tag) or python not in ("3.11","3.12","3.13","3.14"):
        raise ValueError("Invalid trusted image configuration")
    return f"""FROM {base_tag} AS sdk
FROM python:{python}-slim
COPY --from=ghcr.io/astral-sh/uv:0.9.23 /uv /usr/local/bin/uv
COPY --from=sdk /opt/runner /opt/runner
RUN python -I -m pip --isolated install --disable-pip-version-check --no-input --no-cache-dir --only-binary=:all: --index-url https://pypi.org/simple 'pydantic>=2.10,<3'
"""


def dockerfile(base_tag, dev):
    if not re.fullmatch(r"zergs-project-base:[a-f0-9]{64}", base_tag):
        raise ValueError("Invalid immutable project base")
    no_dev = "" if dev else " --no-dev"
    return f"""FROM {base_tag}
WORKDIR /opt/project
COPY project/pyproject.toml project/uv.lock ./
RUN uv sync --locked --no-install-project --no-build --no-config --no-sources --no-python-downloads --python /usr/local/bin/python --default-index https://pypi.org/simple{no_dev}
COPY project/ ./
ENV HOME=/tmp OPENBLAS_NUM_THREADS=1 OMP_NUM_THREADS=1 MKL_NUM_THREADS=1 NUMEXPR_NUM_THREADS=1 PYTHONDONTWRITEBYTECODE=1
USER 65532:65532
ENTRYPOINT {json.dumps(["python","-I","-B","-u","-c",ENTRY])}
"""


def record_path(directory, digest):
    if not re.fullmatch(SHA, digest):
        raise ValueError("Invalid snapshot ID")
    return directory / ("project-record-" + digest + ".json")


def read_record(directory, digest):
    path = record_path(directory, digest)
    result = json.loads(path.read_text())
    if result.get("snapshot") != digest or not re.fullmatch(IMAGE_PATTERN,result.get("image_id","")):
        raise ValueError("Invalid project record")
    return result


def save_record(directory, result):
    path=record_path(directory,result["snapshot"])
    with NamedTemporaryFile(dir=directory,delete=False) as tmp:
        name=Path(tmp.name)
        try:
            tmp.write(json.dumps(result).encode());tmp.flush();os.fsync(tmp.fileno());os.replace(name,path)
        finally:
            name.unlink(missing_ok=True)


def build_base(python):
    sdk=inspect_image(DEFAULT_IMAGE)
    sdk_id=sdk["Id"]
    sdk_tag="zergs-strategy-base:"+sdk_id.removeprefix("sha256:")
    _docker(["docker","image","tag",sdk_id,sdk_tag])
    tag="zergs-project-base:build-"+uuid4().hex[:12]
    with TemporaryDirectory(prefix="zergs-project-base-") as directory:
        path=Path(directory)
        (path/"Dockerfile").write_text(base_dockerfile(sdk_tag,python))
        subprocess.run(["docker","build","--pull=false","-t",tag,str(path)],timeout=900,check=True)
    base_id=inspect_image(tag)["Id"]
    _docker(["docker","image","tag",base_id,"zergs-project-base:"+base_id.removeprefix("sha256:")])
    _docker(["docker","image","rm",tag],timeout=20)
    return sdk_id,base_id


def build_image(snap, digest, dev, project_base):
    base_id=inspect_image(project_base)["Id"]
    base_tag="zergs-project-base:"+base_id.removeprefix("sha256:")
    _docker(["docker","image","tag",base_id,base_tag])
    tag="zergs-project-"+("test" if dev else "runtime")+":"+digest[:16]+"-"+uuid4().hex[:8]
    with TemporaryDirectory(prefix="zergs-project-") as directory:
        root=Path(directory)
        (root/"Dockerfile").write_text(dockerfile(base_tag,dev)+f"\nLABEL zergs.project.snapshot={digest} zergs.project.engine={snap.engine}\n")
        project=root/"project";project.mkdir()
        for filename,text in snap.files.items():
            dest=project/filename
            dest.parent.mkdir(parents=True,exist_ok=True)
            dest.write_text(text,encoding="utf-8")
        (project/"tests").mkdir(exist_ok=True)
        subprocess.run(["docker","build","--pull=false","-t",tag,str(root)],timeout=900,check=True)
    image=inspect_image(tag)
    if image["Config"]["User"]!="65532:65532" or image["Config"]["Entrypoint"]!=["python","-I","-B","-u","-c",ENTRY]:
        raise ValueError("Unexpected project runner configuration")
    return tag,image["Id"]


def run_sandbox(image_id,script,args=(),timeout=90):
    """Fixed command and bounded output; never exec from a controller shell."""
    if not re.fullmatch(IMAGE_PATTERN,image_id):
        raise ValueError("Invalid image ID")
    name="zergs-project-"+uuid4().hex
    process=None
    created=False
    try:
        options=container_args(name,image_id)
        created=True
        _docker(options[:-1]+["--entrypoint","python",image_id,"-I","-B","-u","-c",script,*args])
        process=subprocess.Popen(["docker","start","--attach",name],stdin=subprocess.DEVNULL,
                                 stdout=subprocess.PIPE,stderr=subprocess.STDOUT)
        output=bytearray()
        deadline=monotonic()+timeout
        with selectors.DefaultSelector() as selector:
            selector.register(process.stdout,selectors.EVENT_READ)
            while True:
                left=deadline-monotonic()
                if left<=0:
                    raise RuntimeError("Project validation/test timed out")
                if not selector.select(min(left,.25)):
                    continue
                chunk=os.read(process.stdout.fileno(),8192)
                if not chunk:
                    break
                output.extend(chunk)
                if len(output)>64*1024:
                    raise RuntimeError("Project test output exceeded 64 KiB")
        code=process.wait(timeout=max(1,deadline-monotonic()))
        print(output.decode("utf-8","replace"),flush=True)
        if code:
            raise RuntimeError(f"Isolated project command failed (exit {code}); see job log")
    finally:
        cleanup_error=False
        if created:
            try: _docker(["docker","rm","--force","--volumes",name],timeout=10)
            except Exception:
                cleanup_error=True
                print("Container cleanup failed: "+name,flush=True)
        if process is not None:
            if process.poll() is None: process.kill()
            process.wait()
            process.stdout.close()
        if cleanup_error:
            raise RuntimeError("Sandbox cleanup failed; inspect "+name)


def check(directory,digest):
    snap=read_snapshot(directory/("project-snapshot-"+digest+".json"),digest)
    base,runtime_base=build_base(snap.python)
    tag,image=build_image(snap,digest,False,runtime_base)
    try:
        run_sandbox(image,CHECK,[snap.module,snap.class_name,snap.engine])
    except BaseException:
        try: _docker(["docker","image","rm",tag],timeout=20)
        except Exception: pass
        raise
    record={"name":snap.name,"snapshot":digest,"image_id":image,"base_image_id":base,"runtime_base":runtime_base,
            "python":snap.python,"engine":snap.engine,"module":snap.module,"class_name":snap.class_name,
            "checked":True,"tested":False,"created_at":datetime.now(UTC).isoformat()}
    save_record(directory,record)
    return record


def test(directory,digest):
    record=read_record(directory,digest)
    if not record.get("checked"):
        raise ValueError("Check project first")
    record["tested"]=False
    save_record(directory,record)
    # Reuse the exact reviewed snapshot; do not read editable project files.
    snap=read_snapshot(directory/("project-snapshot-"+digest+".json"),digest)
    tag,image=build_image(snap,digest,True,record["runtime_base"])
    try:
        run_sandbox(image,TEST)
    finally:
        try: _docker(["docker","image","rm",tag],timeout=20)
        except Exception: pass
    record["tested"]=True
    save_record(directory,record)
    return record


def approve_project(directory,digest):
    record=read_record(directory,digest)
    if not record.get("checked") or not record.get("tested"):
        raise ValueError("Successful checks and pytest are required")
    inspect_image(record["image_id"])
    profile=PythonEnvironment(name=record["name"],image_id=record["image_id"],
        base_image_id=record["base_image_id"],requirements=[],imports=[],packages={},
        created_at=record["created_at"],project_sha=digest,python_version=record["python"],
        project_module=record["module"],project_class=record["class_name"],engine=record.get("engine","sdk"))
    publish(directory,profile)
    return record


def main():
    parser=argparse.ArgumentParser()
    parser.add_argument("--directory",type=Path,required=True)
    parser.add_argument("--snapshot",required=True)
    parser.add_argument("--action",choices=("check","test"),required=True)
    parser.add_argument("--result-file",type=Path,required=True)
    args=parser.parse_args()
    def interrupt(*_): raise KeyboardInterrupt()
    signal.signal(signal.SIGTERM,interrupt)
    try:
        record=(check if args.action=="check" else test)(args.directory,args.snapshot)
        args.result_file.write_text(json.dumps(record))
    except BaseException as exc:
        print(type(exc).__name__+": "+str(exc),flush=True)
        raise SystemExit(1) from None


if __name__=="__main__":
    main()
