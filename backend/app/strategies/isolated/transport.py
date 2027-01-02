"""Trusted local Docker CLI transport. No Docker socket in API or worker."""
import os
import re
import selectors
import subprocess
import sys
from time import monotonic
from uuid import uuid4

from app.backtest.runner import BacktestCancelled
from app.strategies.isolated.protocol import MAX_REPLY, SandboxError

DEFAULT_IMAGE = "zergs-strategy-runner:0.9.0-dev"


def container_args(name, image_id):
    return [
        "docker", "create", "--pull=never", "--name", name,
        "--label", "zergs.strategy.sandbox=1", "--interactive",
        "--network=none", "--ipc=none", "--cgroupns=private", "--read-only",
        "--tmpfs", "/tmp:rw,noexec,nosuid,nodev,size=16m",
        "--user", "65532:65532", "--cap-drop=ALL",
        "--security-opt", "no-new-privileges",
        "--memory", "256m", "--memory-swap", "256m", "--cpus", "1",
        "--pids-limit", "32", "--ulimit", "nofile=64:64", "--ulimit", "core=0:0",
        "--log-driver=none", image_id,
    ]


def _docker(args, timeout=20):
    try:
        return subprocess.run(args, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                              check=True, timeout=timeout).stdout
    except subprocess.TimeoutExpired as exc:
        raise SandboxError(f"Docker {args[1]} operation timed out after {timeout}s") from exc
    except subprocess.CalledProcessError as exc:
        raise SandboxError(f"Docker {args[1]} operation failed (exit {exc.returncode})") from exc
    except OSError as exc:
        raise SandboxError(f"Docker {args[1]} command unavailable") from exc


def inspect_image_id(image, *, timeout=20):
    try:
        raw = _docker(["docker", "image", "inspect", "--format", "{{.Id}}", image], timeout=timeout)
        image_id = raw.decode("ascii").strip()
    except SandboxError as exc:
        raise SandboxError(f"Runner image {image}: {exc}") from exc
    except UnicodeError as exc:
        raise SandboxError("Invalid Docker image inspection result") from exc
    if not re.fullmatch(r"sha256:[a-f0-9]{64}", image_id):
        raise SandboxError("Expected local immutable runner image ID")
    return image_id


class PipeChannel:
    """Linux pipe transport, bounded reads/writes and an absolute deadline."""
    def __init__(self, process, cancelled=None, total_seconds=900):
        self.process = process
        self.cancelled = cancelled
        self.deadline = monotonic() + total_seconds
        self.stdin = process.stdin.fileno()
        self.stdout = process.stdout.fileno()
        os.set_blocking(self.stdin, False)
        os.set_blocking(self.stdout, False)

    def _wait(self, fd, event, deadline):
        with selectors.DefaultSelector() as selector:
            selector.register(fd, event)
            while True:
                if self.cancelled and self.cancelled():
                    raise BacktestCancelled()
                left = min(self.deadline, deadline) - monotonic()
                if left <= 0:
                    raise SandboxError("Strategy response or run time limit exceeded")
                if selector.select(min(0.1, left)):
                    return

    def exchange(self, frame, timeout=2):
        deadline = monotonic() + timeout
        remaining = memoryview(frame)
        try:
            while remaining:
                self._wait(self.stdin, selectors.EVENT_WRITE, deadline)
                try:
                    count = os.write(self.stdin, remaining)
                except BlockingIOError:
                    continue
                remaining = remaining[count:]
            result = bytearray()
            while True:
                self._wait(self.stdout, selectors.EVENT_READ, deadline)
                try:
                    chunk = os.read(self.stdout, min(8192, MAX_REPLY + 1 - len(result)))
                except BlockingIOError:
                    continue
                if not chunk:
                    raise SandboxError("Strategy process exited without a response")
                result.extend(chunk)
                if len(result) > MAX_REPLY:
                    raise SandboxError("Strategy response exceeds byte limit")
                if b"\n" in result:
                    if result.count(b"\n") != 1 or not result.endswith(b"\n"):
                        raise SandboxError("Unexpected extra strategy output")
                    return bytes(result)
        except OSError as exc:
            raise SandboxError("Strategy IPC failed") from exc


class DockerSandbox:
    def __init__(self, image=DEFAULT_IMAGE, *, cancelled=None, total_seconds=900):
        self.image = image
        self.cancelled = cancelled
        self.total_seconds = total_seconds
        self.name = "zergs-strategy-" + uuid4().hex
        self.image_id = None
        self.process = None
        self.channel = None
        self.created = False

    def __enter__(self):
        self.image_id = inspect_image_id(self.image)
        try:
            if self.cancelled and self.cancelled():
                raise BacktestCancelled()
            # Create before attaching, so a failed/aborted attach can always
            # be removed by its unique name, even if the worker has not started.
            self.created = True
            _docker(container_args(self.name, self.image_id))
            self.process = subprocess.Popen(
                ["docker", "start", "--attach", "--interactive", self.name],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                bufsize=0,
            )
            self.channel = PipeChannel(self.process, self.cancelled, self.total_seconds)
            return self
        except BaseException:
            self._close(suppress_error=True)
            raise

    def exchange(self, frame, timeout=2):
        return self.channel.exchange(frame, timeout)

    def _close(self, suppress_error=False):
        error = None
        if self.created:
            try:
                _docker(["docker", "rm", "--force", "--volumes", self.name], timeout=10)
            except SandboxError as exc:
                error = exc
        if self.process is not None:
            if self.process.poll() is None:
                self.process.kill()
            self.process.wait()
            self.process.stdin.close()
            self.process.stdout.close()
        if error:
            message = "Runner cleanup failed; inspect Docker container " + self.name
            if not suppress_error:
                raise SandboxError(message) from error
            print(message, file=sys.stderr)

    def __exit__(self, exc_type, exc, tb):
        self._close(suppress_error=exc_type is not None)
