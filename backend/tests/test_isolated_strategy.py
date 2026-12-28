"""Protocol/adapter tests without Docker. Only a fixed trusted fixture executes here."""
import io
import subprocess
import selectors
from time import monotonic
import sys
import unittest

from app.backtest.data import StrategySpec
from app.backtest.runner import BacktestCancelled, Close, Submit
from app.strategies.sdk import run_strategy
from app.strategies.isolated.host import RemoteStrategy
from app.strategies.isolated.protocol import (
    MAX_REPLY, MAX_REQUEST, VERSION, SandboxError, decode, decode_commands, encode,
)
from app.strategies.isolated.transport import PipeChannel, container_args
from app.strategies.isolated.worker import serve
from benchmarks.isolated_strategy_smoke import fixture, GOOD_SOURCE


class FixtureChannel:
    """Fixed fixture subprocess, not a sandbox and never used by production."""
    def __enter__(self):
        self.child = subprocess.Popen(
            [sys.executable, "-u", "-c", "import sys; from app.strategies.isolated.worker import serve; serve(sys.stdin.buffer,sys.stdout.buffer,guard=lambda:None)"],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            bufsize=0,
        )
        self.pipe = PipeChannel(self.child, total_seconds=15)
        self.sent = []
        return self

    def exchange(self, frame, timeout):
        self.sent.append(decode(frame, MAX_REQUEST))
        return self.pipe.exchange(frame, timeout)

    def __exit__(self, *exc):
        self.child.kill()
        self.child.wait()
        self.child.stdin.close()
        self.child.stdout.close()


class IsolatedStrategyTests(unittest.TestCase):
    def test_fixed_sdk_fixture_roundtrip(self):
        inputs = fixture()
        with FixtureChannel() as channel:
            result = run_strategy(inputs, lambda env: RemoteStrategy(env, channel, GOOD_SOURCE, {}),
                                  signal_timeframe="1m",
                                  strategy_spec=StrategySpec.from_parameters("fixture", "1", {}))
            self.assertEqual(len(result.trades), 1)
            self.assertEqual(result.processed_bars, 8)
            self.assertEqual([x["kind"] for x in channel.sent], ["init"]+["warmup"]*2+["signal"]*8)
            for message in channel.sent[3:]:
                self.assertEqual(set(message["data"]), {"index", "bar", "account"})
                self.assertNotIn("dataset", message["data"])
                bar, account = message["data"]["bar"], message["data"]["account"]
                self.assertLessEqual(bar["candle"]["close_time"], account["candle"]["close_time"])

    def test_command_validation(self):
        self.assertIsInstance(decode_commands([{"type":"Submit","data":{
            "request":{"side":"long","margin":"10"}}}])[0], Submit)
        self.assertIsInstance(decode_commands([{"type":"Close","data":{"position_id":"a"}}])[0], Close)
        cases = [
            [{"type":"exec","data":{}}],
            [{"type":"Submit","data":{"request":{"side":"long","margin":"1e999999999"}}}],
            [{"type":"Submit","data":{"request":{"side":"long","margin":"10","extra":"x"}}}],
            [{"type":"Close","data":{"position_id":"a","fraction":0.1}}],
            [{"type":"Close","data":{"position_id":"a"}}]*33,
        ]
        for value in cases:
            with self.subTest(value=value[:1]), self.assertRaises(SandboxError):
                decode_commands(value)

    def test_protocol_rejects_malformed_and_oversized(self):
        for raw in (b'{"x":1,"x":2}\n', b'{"x":NaN}\n', b'[]\n', b'{}', b'x'*(MAX_REPLY+1)):
            with self.subTest(raw=raw[:50]), self.assertRaises(SandboxError):
                decode(raw, MAX_REPLY)

    def test_worker_rejects_bad_sequence_without_source_execution(self):
        reader = io.BytesIO(encode({"version":VERSION,"seq":1,"kind":"init","data":{}},MAX_REQUEST))
        writer = io.BytesIO()
        serve(reader, writer, guard=lambda: None)
        self.assertFalse(decode(writer.getvalue(), MAX_REPLY)["ok"])

    def test_guard_runs_before_source(self):
        from app.strategies.isolated.protocol import ENVIRONMENT
        from app.strategies.sdk import StrategyEnvironment
        from app.models.market import Timeframe
        inputs = fixture()
        env = StrategyEnvironment(inputs.dataset.instrument, Timeframe.M1, inputs.dataset.start)
        reader = io.BytesIO(encode({"version":VERSION,"seq":0,"kind":"init","data":{
            "source":"raise RuntimeError('source ran')",
            "environment":ENVIRONMENT.dump_python(env,mode="json"),
            "parameters":{},"class_name":None}},MAX_REQUEST))
        writer = io.BytesIO()
        def guard():
            raise SandboxError("isolation rejected")
        serve(reader,writer,guard=guard)
        response=decode(writer.getvalue(),MAX_REPLY)
        self.assertIn("isolation rejected",response["error"])
        self.assertNotIn("source ran",response["error"])

    def test_container_vector_no_privileges_mounts_or_network(self):
        args = container_args("fixture", "sha256:"+"a"*64)
        for option in ("--network=none", "--read-only", "--cap-drop=ALL", "--pull=never", "--ipc=none", "--cgroupns=private"):
            self.assertIn(option, args)
        for option in ("--privileged", "--volume", "-v", "--mount", "--env-file", "--pid=host"):
            self.assertNotIn(option, args)
        self.assertIn("65532:65532", args)
        self.assertIn("256m", args)
        self.assertIn("no-new-privileges", args)

    def test_host_rejects_invalid_sequence_or_warmup_commands(self):
        class Fake:
            def exchange(self, frame, timeout):
                msg = decode(frame, MAX_REQUEST)
                return encode({"version":VERSION,"seq":msg["seq"]+1,"ok":True,"commands":[]},MAX_REPLY)
        with self.assertRaisesRegex(SandboxError,"sequence"):
            run_strategy(fixture(),lambda env:RemoteStrategy(env,Fake(),GOOD_SOURCE,{}))

    def test_pipe_timeout_and_cancel(self):
        with FixtureChannel() as channel:
            # No message has been sent to child: nothing can arrive.
            with self.assertRaisesRegex(SandboxError,"time limit"):
                channel.pipe._wait(channel.pipe.stdout,selectors.EVENT_READ, monotonic()+.03)
            channel.pipe.cancelled=lambda:True
            with self.assertRaises(BacktestCancelled):
                channel.pipe.exchange(b'{}\n')
