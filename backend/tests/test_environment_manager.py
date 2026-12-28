"""Portable environment-control tests; do not invoke Docker or sockets."""
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from unittest import TestCase
from unittest.mock import patch,Mock
from pydantic import ValidationError

from app.strategies.isolated.manager_protocol import EnvironmentBuildRequest,MAX_MANAGER_REPLY
from app.strategies.isolated.environment_manager import BuildManager,handle,ManagerConflict
from app.strategies.isolated.protocol import encode,decode


class ManagerTests(TestCase):
    def test_validate_only_presets_or_pinned_packages(self):
        EnvironmentBuildRequest(name="technical",preset="technical")
        EnvironmentBuildRequest(name="custom",requirements=["numpy==2.2.6"],imports=["numpy"])
        for bad in (
            {"name":"abc","preset":"evil"},
            {"name":"abc","preset":"standard","requirements":["numpy==2.2.6"]},
            {"name":"abc","requirements":["x @ https://evil.example/x.whl"],"imports":["x"]},
            {"name":"abc","requirements":["numpy==2.2.6"],"imports":["numpy"],"docker_args":["--privileged"]},
            {"name":"../foo","preset":"technical"},
        ):
            with self.subTest(bad=bad),self.assertRaises(ValidationError):
                EnvironmentBuildRequest.model_validate(bad)

    def test_fixed_subprocess_one_build_and_failure(self):
        with TemporaryDirectory() as directory:
            manager=BuildManager(Path(directory))
            process=Mock()
            process.poll.return_value=None
            with patch("app.strategies.isolated.environment_manager.subprocess.Popen",return_value=process) as launch:
                job=manager.start(EnvironmentBuildRequest(name="tech",preset="technical"))
                self.assertEqual(job["status"],"building")
                args=launch.call_args.args[0]
                self.assertNotIn("docker",args)
                self.assertIn("app.strategies.isolated.environments",args)
                self.assertIn("--preset",args)
                self.assertNotIn("--base",args)
                with self.assertRaises(ManagerConflict):
                    manager.start(EnvironmentBuildRequest(name="second",preset="standard"))
            process.poll.return_value=1
            process.returncode=1
            self.assertEqual(manager.poll()["status"],"failed")
            self.assertEqual(BuildManager(Path(directory)).poll()["status"],"failed")

    def test_restart_marks_interrupted_build_failed(self):
        with TemporaryDirectory() as directory:
            manager=BuildManager(Path(directory))
            manager.job={"id":"x","name":"tech","status":"building","image_id":None,"error":None}
            manager.save()
            self.assertEqual(BuildManager(Path(directory)).job["status"],"failed")

    def test_manager_protocol_rejects_raw_docker_operation(self):
        class Lines:
            def __init__(self):self.out=[]
            def read(self,limit,deadline):return encode({"op":"docker","args":["run","--privileged"]},limit)
            def write(self,data,deadline):self.out.append(decode(data,MAX_MANAGER_REPLY))
        lines=Lines()
        manager=Mock()
        with patch("app.strategies.isolated.environment_manager.SocketLines",return_value=lines):
            handle(None,manager,Event())
        manager.start.assert_not_called()
        self.assertEqual(lines.out[0]["status"],422)
