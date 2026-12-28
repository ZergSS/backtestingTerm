"""Operator CLI for building and approving offline strategy runner environments."""
import argparse
from datetime import UTC,datetime
import fcntl
import json
import os
from pathlib import Path
import re
import stat
import signal
import subprocess
from tempfile import TemporaryDirectory,NamedTemporaryFile
from uuid import uuid4

from app.strategies.isolated.environment_registry import (
    IMAGE_PATTERN, NAME_PATTERN, MAX_PROFILES, MAX_REGISTRY, REGISTRY_NAME,
    PythonEnvironment, normalize_imports, normalize_requirements, read_registry,
)
from app.strategies.isolated.host import run_isolated
from app.strategies.isolated.transport import DEFAULT_IMAGE, _docker

PRESETS={
    "standard":(["numpy==2.2.6","pandas==2.2.3"],["numpy","pandas"]),
    "technical":(["numpy==2.2.6","pandas==2.2.3","TA-Lib==0.6.8"],["numpy","pandas","talib"]),
}
PACKAGES_PATH="/opt/strategy-packages"
ENTRYPOINT=["python","-I","-B","-u","-c",
    "import sys; sys.path.insert(0, '/opt/runner'); from app.strategies.isolated.worker import main; sys.path.append('/opt/strategy-packages'); main()"]


def dockerfile(base_tag):
    # base_tag is generated from a validated image ID, never user input.
    if not re.fullmatch(r"zergs-strategy-base:[a-f0-9]{64}",base_tag):
        raise ValueError("Invalid base tag")
    return f"""FROM {base_tag}
USER 0:0
COPY requirements.txt /tmp/zergs-requirements.txt
RUN python -I -m pip --isolated install --disable-pip-version-check --no-input --no-cache-dir --no-compile --only-binary=:all: --index-url https://pypi.org/simple --target {PACKAGES_PATH} -r /tmp/zergs-requirements.txt
ENV OPENBLAS_NUM_THREADS=1 OMP_NUM_THREADS=1 MKL_NUM_THREADS=1 NUMEXPR_NUM_THREADS=1
USER 65532:65532
ENTRYPOINT {json.dumps(ENTRYPOINT)}
"""


def inspect_image(ref):
    obj=json.loads(_docker(["docker","image","inspect",ref]))[0]
    if not re.fullmatch(IMAGE_PATTERN,obj["Id"]):
        raise ValueError("Invalid Docker image ID")
    return obj


def private_dir(directory):
    directory.mkdir(mode=0o700,parents=True,exist_ok=True)
    info=directory.stat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid!=os.getuid() or info.st_mode&0o077:
        raise ValueError("Choose a private operator-owned directory (0700)")


def publish(directory,profile):
    private_dir(directory)
    path=directory/REGISTRY_NAME
    lock=os.open(directory/(REGISTRY_NAME+".lock"),os.O_CREAT|os.O_RDWR|os.O_NOFOLLOW,0o600)
    try:
        fcntl.flock(lock,fcntl.LOCK_EX)
        entries=read_registry(path,owner=os.getuid())
        if any(p.image_id==profile.image_id for p in entries):
            return
        if len(entries)>=MAX_PROFILES:
            raise ValueError("Environment registry full")
        entries.append(profile)
        raw=json.dumps({"version":1,"profiles":[p.model_dump(mode="json") for p in entries]},
                       ensure_ascii=False,indent=2).encode()
        if len(raw)>MAX_REGISTRY:
            raise ValueError("Environment registry exceeds size limit")
        with NamedTemporaryFile(dir=directory,delete=False) as tmp:
            temp=Path(tmp.name)
            try:
                tmp.write(raw)
                tmp.flush()
                os.fsync(tmp.fileno())
                os.replace(temp,path)
            finally:
                temp.unlink(missing_ok=True)
    finally:
        os.close(lock)


def installed_packages(image_id):
    # Read package metadata only, without importing installed libraries or executing
    # their .pth files. This is a fixed command run by the trusted local operator.
    script=("import json,importlib.metadata as m;"
            "print(json.dumps({d.metadata['Name']:d.version for d in "
            "m.distributions(path=['/opt/strategy-packages'])}))")
    raw=_docker(["docker","run","--rm","--pull=never","--network=none","--read-only",
        "--user","65532:65532","--cap-drop=ALL","--security-opt","no-new-privileges",
        "--memory","256m","--memory-swap","256m","--cpus","1","--pids-limit","32",
        "--entrypoint","python",image_id,"-I","-B","-c",script],timeout=30)
    packages=json.loads(raw)
    return {re.sub(r"[-_.]+","-",name).lower():version for name,version in packages.items()}


def smoke_source(modules):
    code=("from importlib import import_module\n"
          "from app.strategies.sdk import SignalStrategy\n"
          "class CheckImports(SignalStrategy):\n"
          "    def __init__(self, environment):\n"
          "        super().__init__(environment)\n")
    for module in normalize_imports(modules):
        code+=f"        import_module({module!r})\n"
    if "talib" in modules:
        code+=("        import numpy as np\n"
               "        import talib\n"
               "        assert float(talib.EMA(np.array([1.,2.,3.,4.,5.]), timeperiod=3)[-1]) == 4.0\n")
    code+="    def on_signal(self, context):\n        return None\n"
    return code


def build(name,requirements,modules,base,directory):
    if not re.fullmatch(NAME_PATTERN,name):
        raise ValueError("Use lowercase name, letters/numbers/hyphens, max 48")
    pins=normalize_requirements(requirements)
    imports=normalize_imports(modules)
    private_dir(directory)
    base_image=inspect_image(base)
    base_entry=["python","-I","-B","-u","-c",
        "import sys; sys.path.insert(0, '/opt/runner'); from app.strategies.isolated.worker import main; main()"]
    if base_image["Config"]["Entrypoint"]!=base_entry or base_image["Config"]["User"]!="65532:65532":
        raise ValueError("Expected the SDK-only runner base image")
    base_id=base_image["Id"]
    base_tag="zergs-strategy-base:"+base_id.removeprefix("sha256:")
    tag=f"zergs-strategy-env:{name}-{uuid4().hex[:12]}"
    _docker(["docker","image","tag",base_id,base_tag])
    # The build sees only these two generated files, no project, keys or host mounts.
    with TemporaryDirectory(prefix="zergs-env-") as temp:
        path=Path(temp)
        (path/"Dockerfile").write_text(dockerfile(base_tag))
        (path/"requirements.txt").write_text("\n".join(pins)+"\n")
        subprocess.run(["docker","build","--pull=false","-t",tag,str(path)],
                       check=True,timeout=900)
    image=inspect_image(tag)
    layers=base_image["RootFS"]["Layers"]
    if image["RootFS"]["Layers"][:len(layers)]!=layers or image["Config"]["Entrypoint"]!=ENTRYPOINT:
        raise ValueError("Built image does not match approved base and entrypoint")
    image_id=image["Id"]
    packages=installed_packages(image_id)
    for pin in pins:
        package,version=pin.split("==")
        if packages.get(package)!=version:
            raise ValueError("Installed version differs from requested pin: "+package)
    # The actual import/indicator test uses the same restricted container as Backtest.
    from benchmarks.isolated_strategy_smoke import fixture
    result=run_isolated(fixture(),smoke_source(imports),image=image_id,signal_timeframe="1m",
                        total_seconds=60)
    if result.processed_bars!=8 or result.trades:
        raise ValueError("Environment import smoke did not complete as expected")
    profile=PythonEnvironment(name=name,image_id=image_id,base_image_id=base_id,
        requirements=pins,imports=imports,packages=packages,created_at=datetime.now(UTC).isoformat())
    publish(directory,profile)
    return profile


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--directory",type=Path,default=Path.home()/".local/run/zergs-strategy")
    commands=parser.add_subparsers(dest="action",required=True)
    commands.add_parser("list")
    builder=commands.add_parser("build")
    builder.add_argument("--name",required=True)
    group=builder.add_mutually_exclusive_group(required=True)
    group.add_argument("--preset",choices=PRESETS)
    group.add_argument("--requirements",type=Path)
    builder.add_argument("--import",dest="modules",action="append",default=[])
    builder.add_argument("--base",default=DEFAULT_IMAGE)
    builder.add_argument("--result-file",type=Path,help=argparse.SUPPRESS)
    args=parser.parse_args()
    if args.action=="list":
        profiles=read_registry(args.directory/REGISTRY_NAME,owner=os.getuid())
        print(json.dumps([p.model_dump(mode="json") for p in profiles],indent=2))
        return
    if args.preset:
        requirements,modules=PRESETS[args.preset]
        modules=modules+args.modules
    else:
        if args.requirements.stat().st_size>8192:
            parser.error("requirements file too large")
        requirements=args.requirements.read_text().splitlines()
        modules=args.modules
    def interrupt(*_):
        raise KeyboardInterrupt()
    signal.signal(signal.SIGTERM,interrupt)
    try:
        profile=build(args.name,requirements,modules,args.base,args.directory)
    except KeyboardInterrupt:
        raise SystemExit(130) from None
    if args.result_file:
        args.result_file.write_text(profile.model_dump_json())
    print("PASS: offline imports, isolation and immutable environment registered")
    print(profile.model_dump_json(indent=2))


if __name__=="__main__":
    main()
