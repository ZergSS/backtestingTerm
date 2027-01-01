"""Unix-socket broker integration without Docker or user-code execution."""
import os
from pathlib import Path
import socket
from tempfile import TemporaryDirectory
from threading import Event, Thread
from time import monotonic, sleep
import unittest

from app.backtest.runner import BacktestCancelled
from app.strategies.isolated.broker import OPEN, SocketLines, serve
from app.strategies.isolated.broker_client import BrokerSandbox
from app.strategies.isolated.host import run_isolated
from app.strategies.isolated.protocol import MAX_REQUEST, MAX_REPLY, SandboxError, VERSION, decode, encode
from benchmarks.isolated_strategy_smoke import fixture, GOOD_SOURCE

IMAGE = "sha256:" + "a" * 64


class FakeFactory:
    """A fake container that returns commands as data, never executes source."""
    def __init__(self):
        self.opened = 0
        self.closed = 0
        self.stall = False
        self.cleanup_failure = False
        self.entered_exchange = Event()
        self.cleaned = Event()
        self.frames = []

    def __call__(self, image_id, *, cancelled, total_seconds):
        outer = self

        class Sandbox:
            def __enter__(self):
                outer.opened += 1
                self.image_id = image_id
                outer.cleaned.clear()
                return self

            def exchange(self, raw, timeout):
                msg = decode(raw, MAX_REQUEST)
                outer.frames.append(msg)
                if outer.stall:
                    outer.entered_exchange.set()
                    deadline = monotonic() + 3
                    while not cancelled() and monotonic() < deadline:
                        sleep(.01)
                    raise BacktestCancelled()
                cmds = []
                if msg["kind"] == "signal":
                    if msg["data"]["index"] == 2:
                        cmds = [{"type": "Submit", "data": {"request": {"side": "long", "margin": "10"}}}]
                    elif msg["data"]["account"]["positions"]:
                        position = msg["data"]["account"]["positions"][0]
                        cmds = [{"type": "Close", "data": {"position_id": position["id"]}}]
                return encode({"version": VERSION, "seq": msg["seq"], "ok": True, "commands": cmds}, MAX_REPLY)

            def __exit__(self, *exc):
                outer.closed += 1
                outer.cleaned.set()
                if outer.cleanup_failure:
                    raise SandboxError("Runner cleanup failed")
        return Sandbox()


class BrokerTests(unittest.TestCase):
    def setUp(self):
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM):
                pass
        except PermissionError:
            self.skipTest("Unix sockets forbidden in this execution environment")
        self.temp = TemporaryDirectory()
        self.path = Path(self.temp.name) / "runner.sock"
        self.stop, self.ready = Event(), Event()
        self.fake = FakeFactory()
        self.thread = Thread(target=serve, args=(self.path, IMAGE),
                             kwargs={"stopping": self.stop, "ready": self.ready,
                                     "sandbox_factory": self.fake}, daemon=True)
        self.thread.start()
        self.assertTrue(self.ready.wait(3))

    def tearDown(self):
        self.stop.set()
        self.thread.join(5)
        self.assertFalse(self.thread.is_alive())
        self.assertFalse(self.path.exists())
        self.temp.cleanup()

    def test_roundtrip_fixed_image_and_cleanup_ack(self):
        result = run_isolated(fixture(), GOOD_SOURCE, signal_timeframe="1m", broker_socket=self.path)
        self.assertEqual(len(result.trades), 1)
        self.assertEqual(result.processed_bars, 8)
        self.assertEqual(self.fake.opened, self.fake.closed)
        self.assertEqual([msg["kind"] for msg in self.fake.frames],
                         ["init"] + ["warmup"] * 2 + ["signal"] * 8)
        self.assertEqual(os.stat(self.path).st_mode & 0o777, 0o600)

    def test_reject_arbitrary_launch_arguments(self):
        with socket.socket(socket.AF_UNIX) as sock:
            sock.connect(str(self.path))
            lines = SocketLines(sock)
            lines.write(encode({**OPEN, "image": "untrusted", "mount": "/"}, MAX_REQUEST), monotonic()+2)
            reply = decode(lines.read(MAX_REPLY, monotonic()+2), MAX_REPLY)
            self.assertEqual(reply["op"], "error")
        self.assertEqual(self.fake.opened, 0)

    def test_cancellation_disconnect_cleans_and_reuses_broker(self):
        self.fake.stall = True
        cancel = Event()
        def request_cancel():
            if self.fake.entered_exchange.wait(2):
                cancel.set()
        t = Thread(target=request_cancel, daemon=True)
        t.start()
        with self.assertRaises(BacktestCancelled):
            with BrokerSandbox(self.path, cancelled=cancel.is_set) as transport:
                transport.exchange(encode({"version": VERSION, "seq": 0, "kind": "init", "data": {}},
                                          MAX_REQUEST))
        t.join(3)
        self.assertTrue(self.fake.cleaned.wait(3))
        self.fake.stall = False
        with BrokerSandbox(self.path):
            pass
        self.assertEqual(self.fake.opened, self.fake.closed)

    def test_cleanup_failure_cannot_return_success(self):
        self.fake.cleanup_failure = True
        with self.assertRaisesRegex(SandboxError, "cleanup failed"):
            with BrokerSandbox(self.path):
                pass

    def test_public_directory_and_existing_socket_rejected(self):
        with self.assertRaisesRegex(SandboxError, "already exists"):
            serve(self.path, IMAGE, sandbox_factory=self.fake)
        with TemporaryDirectory() as directory:
            os.chmod(directory, 0o755)
            with self.assertRaisesRegex(SandboxError, "private"):
                serve(Path(directory) / "bad.sock", IMAGE, sandbox_factory=self.fake)


class BrokerProtocolTests(unittest.TestCase):
    def test_handler_rejects_bad_envelope_without_container(self):
        from unittest.mock import patch
        from app.strategies.isolated.broker import handle_connection
        class MemoryLines:
            def __init__(self):
                self.out = []
            def read(self, limit, deadline):
                return encode({**OPEN, "docker_args": ["--privileged"]}, limit)
            def write(self, data, deadline):
                self.out.append(decode(data, MAX_REPLY))
        lines, fake = MemoryLines(), FakeFactory()
        with patch("app.strategies.isolated.broker.SocketLines", return_value=lines):
            handle_connection(None, IMAGE, stopping=Event(), sandbox_factory=fake)
        self.assertEqual(lines.out[0]["op"], "error")
        self.assertEqual(fake.opened, 0)

    def test_handler_cleanup_ack_after_sandbox_exit(self):
        from unittest.mock import patch
        from app.strategies.isolated.broker import CLOSED, CLOSE, handle_connection
        fake = FakeFactory()
        class MemoryLines:
            def __init__(self):
                self.out = []
                self.incoming = iter([OPEN, {"version": VERSION, "seq": 0, "kind": "init", "data": {}}, CLOSE])
            def read(self, limit, deadline):
                return encode(next(self.incoming), limit)
            def write(self, data, deadline):
                reply = decode(data, MAX_REPLY)
                if reply == CLOSED:
                    assert fake.cleaned.is_set()
                self.out.append(reply)
        lines = MemoryLines()
        with patch("app.strategies.isolated.broker.SocketLines", return_value=lines):
            handle_connection(None, IMAGE, stopping=Event(), sandbox_factory=fake)
        self.assertEqual(lines.out[0]["image_id"], IMAGE)
        self.assertTrue(lines.out[1]["ok"])
        self.assertEqual(lines.out[2], CLOSED)


class BrokerOwnerTests(unittest.TestCase):
    def test_owner_lock_refuses_second_broker_and_foreign_path(self):
        from app.strategies.isolated.broker import _socket_owner
        with TemporaryDirectory() as directory:
            path=Path(directory)/"runner.sock"
            with _socket_owner(path):
                with self.assertRaisesRegex(SandboxError,"already exists"):
                    with _socket_owner(path):
                        pass
            path.write_text("not a socket")
            with self.assertRaisesRegex(SandboxError,"not an owned socket"):
                with _socket_owner(path):
                    pass
            self.assertEqual(path.read_text(),"not a socket")

    def test_recover_stale_socket_but_keep_live_socket(self):
        from app.strategies.isolated.broker import _socket_owner
        with TemporaryDirectory() as directory:
            path=Path(directory)/"runner.sock"
            try:
                stale=socket.socket(socket.AF_UNIX,socket.SOCK_STREAM)
            except PermissionError:
                self.skipTest("Unix sockets forbidden in this execution environment")
            with stale:
                stale.bind(str(path))
            self.assertTrue(path.is_socket())
            with _socket_owner(path):
                self.assertFalse(path.exists())
            with socket.socket(socket.AF_UNIX,socket.SOCK_STREAM) as live:
                live.bind(str(path))
                live.listen(1)
                with self.assertRaisesRegex(SandboxError,"running"):
                    with _socket_owner(path):
                        pass
                self.assertTrue(path.is_socket())

    def test_replay_heartbeat_does_not_consume_sequence(self):
        from unittest.mock import patch
        from app.strategies.isolated.broker import CLOSE, CLOSED, PING, PONG, handle_connection
        class MemoryLines:
            def __init__(self):
                self.out = []
                self.incoming = iter([OPEN, {"version": VERSION, "seq": 0, "kind": "init", "data": {}},
                    PING, {"version": VERSION, "seq": 1, "kind": "warmup", "data": {}}, CLOSE])
            def read(self, limit, deadline):
                return encode(next(self.incoming), limit)
            def write(self, data, deadline):
                self.out.append(decode(data, MAX_REPLY))
        lines, fake = MemoryLines(), FakeFactory()
        with patch("app.strategies.isolated.broker.SocketLines", return_value=lines):
            handle_connection(None, IMAGE, stopping=Event(), sandbox_factory=fake, replay=True)
        self.assertEqual(lines.out[2], PONG)
        self.assertEqual(lines.out[3]["seq"], 1)
        self.assertEqual(lines.out[4], CLOSED)
        self.assertEqual(fake.opened, fake.closed)
