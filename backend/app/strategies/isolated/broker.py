"""Private Unix-socket bridge to bounded fixed Docker sandboxes.

Run as a trusted local operator, never in the API container. No TCP listener,
arbitrary docker arguments or paths; images must be operator-approved.
"""
import argparse
from contextlib import contextmanager
from concurrent.futures import ThreadPoolExecutor, wait, FIRST_COMPLETED
import fcntl
import logging
import os
from pathlib import Path
import re
import select
import signal
import socket
import stat
from threading import Event
from time import monotonic

from app.backtest.runner import BacktestCancelled
from app.strategies.isolated.protocol import (
    MAX_REQUEST, MAX_REPLY, VERSION, SandboxError, decode, encode, validate_message,
)
from app.strategies.isolated.transport import DEFAULT_IMAGE, DockerSandbox, _docker
from app.strategies.isolated.parallel import MAX_PARALLEL_WORKERS, runner_slots
from app.strategies.isolated.environment_registry import IMAGE_PATTERN, read_registry, registry_path

log = logging.getLogger(__name__)
BROKER_VERSION = 1
TOTAL_SECONDS = 900
IDLE_SECONDS = 30
REPLAY_TOTAL_SECONDS = 7200
REPLAY_IDLE_SECONDS = 1800
OPEN = {"broker": BROKER_VERSION, "op": "open"}
CLOSE = {"broker": BROKER_VERSION, "op": "close"}
CLOSED = {"broker": BROKER_VERSION, "op": "closed"}
PING = {"broker": BROKER_VERSION, "op": "ping"}
PONG = {"broker": BROKER_VERSION, "op": "pong"}


class SocketLines:
    def __init__(self, sock, cancelled=None):
        self.sock = sock
        self.sock.setblocking(False)
        self.cancelled = cancelled

    def _wait(self, *, write, deadline):
        while True:
            if self.cancelled and self.cancelled():
                raise BacktestCancelled()
            remaining = deadline - monotonic()
            if remaining <= 0:
                raise SandboxError("Broker response or run time limit exceeded")
            rd, wr, _ = select.select([] if write else [self.sock],
                                      [self.sock] if write else [], [], min(.1, remaining))
            if rd or wr:
                return

    def read(self, limit, deadline):
        data = bytearray()
        while True:
            self._wait(write=False, deadline=deadline)
            try:
                part = self.sock.recv(min(8192, limit + 1 - len(data)))
            except BlockingIOError:
                continue
            if not part:
                raise EOFError("Broker connection closed")
            data.extend(part)
            if len(data) > limit:
                raise SandboxError("Broker frame exceeds byte limit")
            if b"\n" in data:
                if data.count(b"\n") != 1 or not data.endswith(b"\n"):
                    raise SandboxError("Broker does not allow pipelined frames")
                return bytes(data)

    def write(self, data, deadline):
        view = memoryview(data)
        while view:
            self._wait(write=True, deadline=deadline)
            try:
                n = self.sock.send(view)
            except BlockingIOError:
                continue
            if n == 0:
                raise EOFError("Broker connection closed")
            view = view[n:]


def _pending(sock):
    """Client must not send another frame while a response is outstanding."""
    if not select.select([sock], [], [], 0)[0]:
        return False
    # EOF, error or unexpected pipelining all terminate the sandbox.
    return True


def handle_connection(sock, image_id, *, stopping, sandbox_factory=DockerSandbox, profile_registry=None, replay=False):
    lines = SocketLines(sock, stopping.is_set)
    total_seconds = REPLAY_TOTAL_SECONDS if replay else TOTAL_SECONDS
    deadline = monotonic() + total_seconds
    def remaining(timeout):
        return min(deadline, monotonic() + timeout)
    def cancelled():
        return stopping.is_set() or _pending(sock)
    try:
        engine = "sdk"
        request=decode(lines.read(MAX_REQUEST, remaining(5)), MAX_REQUEST)
        if request!=OPEN:
            if (set(request)!=set(OPEN)|{"profile_image"} or request.get("broker")!=BROKER_VERSION
                    or request.get("op")!="open" or not isinstance(request.get("profile_image"),str)
                    or not re.fullmatch(IMAGE_PATTERN,request["profile_image"]) or profile_registry is None):
                raise SandboxError("Invalid broker open request")
            try:
                allowed={p.image_id:p for p in read_registry(profile_registry,owner=os.getuid())}
            except (OSError,ValueError) as exc:
                raise SandboxError("Python environment registry unavailable") from exc
            if request["profile_image"] not in allowed:
                raise SandboxError("Python environment not approved by operator")
            image_id=request["profile_image"]
            engine=allowed[image_id].engine
        if replay and engine != "sdk":
            raise SandboxError("Replay requires an SDK environment")
        with sandbox_factory(image_id, cancelled=cancelled, total_seconds=total_seconds) as sandbox:
            lines.write(encode({"broker": BROKER_VERSION, "op": "ready", "image_id": sandbox.image_id},
                               MAX_REPLY), remaining(5))
            seq = 0
            while True:
                raw = lines.read(MAX_REQUEST, remaining(REPLAY_IDLE_SECONDS if replay else IDLE_SECONDS))
                msg = decode(raw, MAX_REQUEST)
                if msg == CLOSE:
                    break
                if replay and msg == PING and seq > 0:
                    lines.write(encode(PONG, MAX_REPLY), remaining(5))
                    continue
                validate_message(msg, ("version", "seq", "kind", "data"), seq)
                kinds = (("native_init",) if seq==0 else ("native_bars","native_run","native_optimize","native_page")) if engine=="backtesting" else (("init",) if seq==0 else ("warmup","signal"))
                if (msg["kind"] not in kinds
                        or not isinstance(msg["data"], dict)):
                    raise SandboxError("Invalid broker SDK request")
                reply = sandbox.exchange(raw, timeout=120 if msg["kind"] in ("native_run","native_optimize") else 15 if seq == 0 else 2)
                lines.write(reply, remaining(5))
                seq += 1
        # A completed run is acknowledged only after successful container removal.
        lines.write(encode(CLOSED, MAX_REPLY), monotonic() + 5)
    except (BacktestCancelled, EOFError, BrokenPipeError, ConnectionResetError):
        return
    except Exception as exc:
        if isinstance(exc, SandboxError):
            message = str(exc)[:1000]
        else:
            log.exception("Broker session failed")
            message = "Internal broker error"
        try:
            lines.write(encode({"broker": BROKER_VERSION, "op": "error", "error": message},
                               MAX_REPLY), monotonic() + 2)
        except (OSError, EOFError, SandboxError, BacktestCancelled):
            pass


@contextmanager
def _socket_owner(path):
    """Exclusive operator-owned lock; recover only a verified stale socket."""
    lock=path.with_name(path.name+".lock")
    fd=os.open(lock,os.O_CREAT|os.O_RDWR|os.O_NOFOLLOW,0o600)
    try:
        info=os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid!=os.getuid() or info.st_mode&0o077:
            raise SandboxError("Invalid broker lock file")
        try:
            fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise SandboxError("Broker socket already exists or broker is running") from exc
        try:
            stale=path.lstat()
        except FileNotFoundError:
            stale=None
        if stale is not None:
            if not stat.S_ISSOCK(stale.st_mode) or stale.st_uid!=os.getuid():
                raise SandboxError("Broker path already exists and is not an owned socket")
            with socket.socket(socket.AF_UNIX,socket.SOCK_STREAM) as probe:
                probe.settimeout(.5)
                try:
                    probe.connect(str(path))
                except ConnectionRefusedError:
                    # Only a refused connection and the same inode prove staleness;
                    # timeout, permission errors, or a responding broker never unlink.
                    current=path.lstat()
                    if (current.st_dev,current.st_ino)!=(stale.st_dev,stale.st_ino):
                        raise SandboxError("Broker socket changed during startup")
                    path.unlink()
                except OSError as exc:
                    raise SandboxError("Broker socket already exists; inspect before removing") from exc
                else:
                    raise SandboxError("Broker socket already exists; broker is running")
        yield
    finally:
        os.close(fd)


def serve(path, image=DEFAULT_IMAGE, *, stopping=None, ready=None, sandbox_factory=DockerSandbox, replay=False, max_workers=1):
    """Only accept a session when a slot is free; cleanup retains its slot."""
    if type(max_workers) is not int or not 1 <= max_workers <= MAX_PARALLEL_WORKERS or (replay and max_workers != 1):
        raise ValueError("Invalid broker concurrency limit")
    stopping = stopping if stopping is not None else Event()
    path = Path(path).absolute()
    parent = path.parent
    info = parent.stat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise SandboxError("Broker directory must be owned by operator and private (0700)")
    with _socket_owner(path):
        image_id = image
        if sandbox_factory is DockerSandbox:
            image_id = _docker(["docker", "image", "inspect", "--format", "{{.Id}}", image]).decode("ascii").strip()
        if not re.fullmatch(r"sha256:[a-f0-9]{64}", image_id):
            raise SandboxError("Expected local immutable runner image ID")
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener:
            listener.bind(str(path))
            try:
                path.chmod(0o600)
                listener.listen(max_workers)
                listener.settimeout(.2)
                if ready is not None:
                    ready.set()

                def session(sock):
                    with sock:
                        handle_connection(sock, image_id, stopping=stopping, sandbox_factory=sandbox_factory,
                                          profile_registry=registry_path(path), replay=replay)

                # No unbounded executor backlog: each admitted socket owns one
                # slot until its handler has exited and sandbox cleanup ran.
                with ThreadPoolExecutor(max_workers=max_workers, thread_name_prefix="sandbox") as pool:
                    active = set()
                    try:
                        while not stopping.is_set():
                            done = {f for f in active if f.done()}
                            for future in done:
                                future.result()
                            active -= done
                            if len(active) >= max_workers:
                                wait(active, timeout=.2, return_when=FIRST_COMPLETED)
                                continue
                            try:
                                sock, _ = listener.accept()
                            except TimeoutError:
                                continue
                            try:
                                active.add(pool.submit(session, sock))
                            except BaseException:
                                sock.close()
                                raise
                    finally:
                        stopping.set()
            finally:
                path.unlink(missing_ok=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--socket", required=True, help="Socket in a private operator-owned directory")
    parser.add_argument("--image", default=DEFAULT_IMAGE)
    args = parser.parse_args()
    stopping = Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, lambda *_: stopping.set())
    logging.basicConfig(level=logging.INFO)
    serve(args.socket, args.image, stopping=stopping, max_workers=runner_slots())


if __name__ == "__main__":
    main()
