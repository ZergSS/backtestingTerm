"""Container-side source execution. NEVER import/run this service in FastAPI."""
import sys
import os
import socket
from pathlib import Path

from app.strategies.sdk import SignalStrategy
from app.strategies.isolated.protocol import (
    BAR, ENVIRONMENT, SIGNAL, MAX_REQUEST, MAX_REPLY, MAX_SOURCE, VERSION,
    SandboxError, decode, encode, encode_commands, validate_message,
)


def check_isolation():
    """Fail closed before executing source if required Linux isolation is absent.

    The first runner supports Linux cgroup v2 with a private cgroup namespace.
    These checks complement Docker security controls, not a proof of immunity
    to vulnerabilities in the shared kernel or trusted image.
    """
    def require(condition, label):
        if not condition:
            raise SandboxError("Isolation preflight failed: " + label)

    require(os.getuid() == 65532 and os.getgid() == 65532, "non-root UID/GID")
    require({name for _, name in socket.if_nameindex()} == {"lo"}, "network namespace")
    require(not any(Path(p).exists() for p in ("/var/run/docker.sock", "/run/docker.sock", "/app/.env")),
            "unexpected host paths")
    try:
        proc = {line.split(":", 1)[0]: line.split(":", 1)[1].strip()
                for line in Path("/proc/self/status").read_text().splitlines() if ":" in line}
        require(int(proc["CapEff"], 16) == 0 and int(proc["CapPrm"], 16) == 0, "capabilities")
        require(proc["NoNewPrivs"] == "1" and proc["Seccomp"] == "2", "privilege/seccomp policy")
        root = next(line.split() for line in Path("/proc/self/mountinfo").read_text().splitlines()
                    if line.split()[4] == "/")
        require("ro" in root[5].split(","), "read-only root filesystem")
        cgroup = Path("/sys/fs/cgroup")
        require(0 < int((cgroup / "memory.max").read_text()) <= 256 * 1024**2, "memory limit")
        require(int((cgroup / "memory.swap.max").read_text()) == 0, "swap limit")
        require(0 < int((cgroup / "pids.max").read_text()) <= 32, "PID limit")
        quota, period = map(int, (cgroup / "cpu.max").read_text().split())
        require(0 < quota <= period, "CPU limit")
    except (OSError, ValueError, KeyError, StopIteration) as exc:
        raise SandboxError("Isolation preflight requires enforced Linux cgroup v2 limits") from exc


def load_strategy(source, environment, parameters, class_name=None):
    if not isinstance(source, str) or not 0 < len(source) <= MAX_SOURCE:
        raise SandboxError("Invalid strategy source length")
    if not isinstance(parameters, dict):
        raise SandboxError("Parameters must be an object")
    namespace = {"__name__": "user_strategy", "__file__": "strategy.py"}
    # This operation is intentionally allowed ONLY in the isolated container.
    exec(compile(source, "strategy.py", "exec"), namespace)
    choices = {name: cls for name, cls in namespace.items()
               if isinstance(cls, type) and cls is not SignalStrategy
               and issubclass(cls, SignalStrategy) and cls.__module__ == "user_strategy"}
    if class_name is None:
        if len(choices) != 1:
            raise SandboxError("Declare exactly one SignalStrategy subclass or select a class")
        cls = next(iter(choices.values()))
    else:
        if not isinstance(class_name, str) or class_name not in choices:
            raise SandboxError("Selected strategy class not found")
        cls = choices[class_name]
    strategy = cls(environment, **parameters)
    if not isinstance(strategy, SignalStrategy) or strategy.environment != environment:
        raise SandboxError("Expected SDK strategy initialized with the supplied environment")
    return strategy


def serve(reader, writer, *, guard):
    strategy = None
    native = None
    seq = 0
    signal_index = -1
    while True:
        raw = reader.readline(MAX_REQUEST + 1)
        if not raw:
            return
        try:
            message = decode(raw, MAX_REQUEST)
            validate_message(message, ("version", "seq", "kind", "data"), seq)
            kind, data = message["kind"], message["data"]
            if seq == 0 and kind == "native_init":
                guard()
                from app.strategies.isolated.native_worker import NativeSession
                native = NativeSession(data)
                result = {}
            elif native is not None:
                if kind == "native_bars":
                    result = native.bars(data)
                elif kind == "native_run" and set(data) in (set(), {"parameters"}):
                    result = native.run(data.get("parameters"))
                elif kind == "native_optimize":
                    result = native.optimize(data)
                elif kind == "native_page":
                    result = native.page(data)
                else:
                    raise SandboxError("Unknown native request")
            elif seq == 0:
                if kind != "init" or not isinstance(data, dict) or set(data) != {
                    "source", "environment", "parameters", "class_name"
                }:
                    raise SandboxError("Expected initialization")
                guard()
                environment = ENVIRONMENT.validate_python(data["environment"])
                strategy = load_strategy(data["source"], environment, data["parameters"], data["class_name"])
                commands = []
            elif kind == "warmup":
                if strategy is None:
                    raise SandboxError("Strategy not initialized")
                signal_index += 1
                strategy._index = signal_index
                if strategy.on_signal_warmup(BAR.validate_python(data)) is not None:
                    raise SandboxError("Warmup must not return trading commands")
                commands = []
            elif kind == "signal":
                if strategy is None:
                    raise SandboxError("Strategy not initialized")
                context = SIGNAL.validate_python(data)
                signal_index += 1
                if context.index != signal_index:
                    raise SandboxError("Signal index mismatch")
                strategy._index = signal_index
                commands = encode_commands(strategy.on_signal(context))
            else:
                raise SandboxError("Unknown message kind")
            response = {"version": VERSION, "seq": seq, "ok": True,
                        **({"result": result} if native is not None else {"commands": commands})}
            writer.write(encode(response, MAX_REPLY))
            writer.flush()
            seq += 1
        except BaseException as exc:
            # Diagnostics are bounded and untrusted; no traceback or host paths.
            # Do not let exception formatting break the protocol.
            try:
                message = str(exc)[:1000]
                writer.write(encode({"version": VERSION, "seq": seq, "ok": False,
                                     "error": type(exc).__name__ + ": " + message}, MAX_REPLY))
                writer.flush()
            except BaseException:
                pass
            return


def main():
    # Keep protocol on stdout, ordinary print on stderr (discarded by host).
    reader, writer = sys.stdin.buffer, sys.stdout.buffer
    sys.stdout = sys.stderr
    serve(reader, writer, guard=check_isolation)


if __name__ == "__main__":
    main()
