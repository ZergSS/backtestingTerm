"""Trusted causal SDK adapter; the host never imports user source."""
from hashlib import sha256

from app.backtest.data import StrategySpec
from app.strategies.sdk import SignalStrategy, run_strategy
from app.strategies.isolated.protocol import (
    BAR, ENVIRONMENT, SIGNAL, MAX_REQUEST, MAX_REPLY, MAX_SOURCE, VERSION,
    SandboxError, decode, decode_commands, encode, validate_message,
)
from app.strategies.isolated.transport import DEFAULT_IMAGE, DockerSandbox


class RemoteStrategy(SignalStrategy):
    def __init__(self, environment, channel, source, parameters, class_name=None):
        super().__init__(environment)
        self.channel = channel
        self.seq = 0
        self._call("init", {"source": source, "environment": ENVIRONMENT.dump_python(environment, mode="json"),
                            "parameters": parameters, "class_name": class_name}, timeout=15)

    def _call(self, kind, data, timeout=2):
        frame = encode({"version": VERSION, "seq": self.seq, "kind": kind, "data": data}, MAX_REQUEST)
        reply = decode(self.channel.exchange(frame, timeout), MAX_REPLY)
        if reply.get("ok") is False:
            validate_message(reply, ("version", "seq", "ok", "error"), self.seq)
            error = reply["error"]
            if not isinstance(error, str) or len(error) > 1100:
                raise SandboxError("Malformed strategy error")
            raise SandboxError("Strategy error: " + "".join(c if c.isprintable() else " " for c in error))
        validate_message(reply, ("version", "seq", "ok", "commands"), self.seq)
        if reply["ok"] is not True:
            raise SandboxError("Invalid strategy response status")
        commands = decode_commands(reply["commands"])
        if kind != "signal" and commands:
            raise SandboxError("Non-trading phase returned commands")
        self.seq += 1
        return commands

    def on_signal_warmup(self, bar):
        self._call("warmup", BAR.dump_python(bar, mode="json"))

    def on_signal(self, context):
        return self._call("signal", SIGNAL.dump_python(context, mode="json"))


def run_isolated(inputs, source, *, signal_timeframe=None, require_full_coverage=False,
                 parameters=None, class_name=None, image=DEFAULT_IMAGE,
                 cancelled=None, progress=None, total_seconds=900, broker_socket=None, profile_image=None):
    if not isinstance(source, str) or not 0 < len(source) <= MAX_SOURCE:
        raise SandboxError("Invalid strategy source length")
    if parameters is None:
        parameters = {}
    if not isinstance(parameters, dict):
        raise SandboxError("Parameters must be a JSON object")
    if broker_socket is not None:
        from app.strategies.isolated.broker_client import BrokerSandbox
        transport = BrokerSandbox(broker_socket, cancelled=cancelled, total_seconds=total_seconds, profile_image=profile_image)
    else:
        if profile_image is not None:
            raise SandboxError("Approved environment selection requires broker")
        transport = DockerSandbox(image, cancelled=cancelled, total_seconds=total_seconds)
    with transport as sandbox:
        spec = StrategySpec.from_parameters("isolated-python", str(VERSION), {
            "source_sha256": sha256(source.encode()).hexdigest(),
            "image_id": sandbox.image_id, "class_name": class_name,
            "parameters": parameters,
        })
        def check_cancelled():
            from time import monotonic
            if monotonic() >= sandbox.channel.deadline:
                raise SandboxError("Strategy run time limit exceeded")
            return bool(cancelled and cancelled())
        return run_strategy(
            inputs, lambda env: RemoteStrategy(env, sandbox, source, parameters, class_name),
            signal_timeframe=signal_timeframe, require_full_coverage=require_full_coverage,
            strategy_spec=spec, cancelled=check_cancelled, progress=progress,
        )
