"""Registry and package builder policy tests; no Docker or downloads."""
from datetime import UTC,datetime
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from app.strategies.isolated.environment_registry import (
    PythonEnvironment, REGISTRY_NAME, normalize_requirements, normalize_imports, read_registry,
)
from app.strategies.isolated.environments import dockerfile, publish, smoke_source
from app.strategies.isolated.broker import OPEN,CLOSE,CLOSED,handle_connection
from app.strategies.isolated.protocol import MAX_REPLY, encode,decode
from threading import Event

IMAGE="sha256:"+"b"*64
BASE="sha256:"+"a"*64


def profile():
    return PythonEnvironment(name="technical",image_id=IMAGE,base_image_id=BASE,
        requirements=["TA-Lib==0.6.8","numpy==2.2.6"],imports=["talib","numpy"],
        packages={"ta-lib":"0.6.8","numpy":"2.2.6"},created_at=datetime.now(UTC).isoformat())


class EnvironmentTests(unittest.TestCase):
    def test_requirements_only_pinned_pypi_names(self):
        self.assertEqual(normalize_requirements(["# sample","TA-Lib==0.6.8","numpy==2.2.6"]),
                         ["numpy==2.2.6","ta-lib==0.6.8"])
        for bad in ("--index-url https://evil.example","numpy>=1","-e .","numpy; python_version>'3'",
                    "foo @ https://evil.example/x.whl","foo==1 --trusted-host evil","../foo",
                    "foo[extra]==1","numpy==1\n--index-url https://evil.example"):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                normalize_requirements([bad])
        with self.assertRaises(ValueError): normalize_requirements(["TA_Lib==1","ta-lib==2"])
        with self.assertRaises(ValueError): normalize_imports(["numpy;bad()"])

    def test_build_context_fixed_and_smoke_source(self):
        text=dockerfile("zergs-strategy-base:"+"a"*64)
        self.assertIn("--only-binary=:all:",text)
        self.assertIn("--target /opt/strategy-packages",text)
        self.assertIn("USER 65532:65532",text)
        self.assertIn("OPENBLAS_NUM_THREADS=1",text)
        self.assertIn("https://pypi.org/simple",text)
        with self.assertRaises(ValueError): dockerfile("evil\nRUN anything")
        source=smoke_source(["numpy","talib"])
        self.assertIn("talib.EMA",source)
        compile(source,"smoke.py","exec")

    def test_registry_atomic_publish_and_private_mode(self):
        with TemporaryDirectory() as directory:
            directory=Path(directory)
            path=directory/REGISTRY_NAME
            self.assertEqual(read_registry(path),[])
            one=profile()
            publish(directory,one); publish(directory,one)
            self.assertEqual(read_registry(path),[one])
            self.assertEqual(path.stat().st_mode&0o777,0o600)
            path.chmod(0o644)
            with self.assertRaises(ValueError): read_registry(path)

    def test_broker_accepts_only_registry_image(self):
        with TemporaryDirectory() as directory:
            path=Path(directory)/REGISTRY_NAME
            publish(Path(directory),profile())
            class Lines:
                def __init__(self,image):
                    self.incoming=iter([{**OPEN,"profile_image":image},CLOSE])
                    self.out=[]
                def read(self,limit,deadline): return encode(next(self.incoming),limit)
                def write(self,data,deadline): self.out.append(decode(data,MAX_REPLY))
            chosen=[]
            class Fake:
                def __init__(self,image_id,**kwargs): self.image_id=image_id;chosen.append(image_id)
                def __enter__(self): return self
                def __exit__(self,*args): pass
            good=Lines(IMAGE)
            with patch("app.strategies.isolated.broker.SocketLines",return_value=good):
                handle_connection(None,BASE,stopping=Event(),sandbox_factory=Fake,profile_registry=path)
            self.assertEqual(chosen,[IMAGE])
            self.assertEqual(good.out[-1],CLOSED)
            unknown=Lines("sha256:"+"c"*64)
            with patch("app.strategies.isolated.broker.SocketLines",return_value=unknown):
                handle_connection(None,BASE,stopping=Event(),sandbox_factory=Fake,profile_registry=path)
            self.assertEqual(chosen,[IMAGE])
            self.assertIn("not approved",unknown.out[0]["error"])
