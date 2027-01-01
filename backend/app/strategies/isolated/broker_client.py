"""Trusted backend transport: Unix socket only, no Docker CLI invocation."""
import re
import socket
from time import monotonic

from app.backtest.runner import BacktestCancelled
from app.strategies.isolated.broker import (
    BROKER_VERSION, CLOSE, CLOSED, OPEN, PING, PONG, SocketLines,
)
from app.strategies.isolated.protocol import MAX_REPLY, MAX_REQUEST, SandboxError, decode, encode


class BrokerSandbox:
    def __init__(self, path, *, cancelled=None, total_seconds=900, profile_image=None):
        self.path = path
        self.profile_image=profile_image
        self.cancelled = cancelled
        self.deadline = monotonic() + total_seconds
        self.image_id = None
        self.sock = None
        self.lines = None
        self.channel = self  # same deadline interface as local Docker transport

    def _deadline(self, timeout):
        return min(self.deadline, monotonic() + timeout)

    def _read(self, deadline):
        raw = self.lines.read(MAX_REPLY, deadline)
        response = decode(raw, MAX_REPLY)
        if response.get("broker") == BROKER_VERSION and response.get("op") == "error":
            msg = response.get("error")
            raise SandboxError(msg[:1000] if isinstance(msg, str) else "Broker failure")
        return raw, response

    def __enter__(self):
        if self.cancelled and self.cancelled():
            raise BacktestCancelled()
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(min(2, max(.01, self.deadline-monotonic())))
        try:
            self.sock.connect(str(self.path))
            self.lines = SocketLines(self.sock, self.cancelled)
            request={**OPEN,"profile_image":self.profile_image} if self.profile_image else OPEN
            self.lines.write(encode(request, MAX_REQUEST), self._deadline(5))
            _, response = self._read(self._deadline(45))
            if (set(response) != {"broker", "op", "image_id"} or response["broker"] != BROKER_VERSION
                    or response["op"] != "ready" or not isinstance(response["image_id"], str)
                    or not re.fullmatch(r"sha256:[a-f0-9]{64}", response["image_id"])):
                raise SandboxError("Invalid broker ready response")
            if self.profile_image and response["image_id"]!=self.profile_image:
                raise SandboxError("Broker returned unexpected environment image")
            self.image_id = response["image_id"]
            return self
        except (OSError, EOFError) as exc:
            self.sock.close()
            raise SandboxError("Python broker unavailable or disconnected") from exc
        except BaseException:
            self.sock.close()
            raise

    def exchange(self, frame, timeout=2):
        deadline = self._deadline(timeout + 2)  # includes the broker hop
        try:
            self.lines.write(frame, deadline)
            return self._read(deadline)[0]
        except (OSError, EOFError) as exc:
            raise SandboxError("Python broker disconnected") from exc

    def ping(self):
        if decode(self.exchange(encode(PING, MAX_REQUEST)), MAX_REPLY) != PONG:
            raise SandboxError("Invalid Replay broker heartbeat")

    def abort(self):
        # Shutdown wakes any in-flight read/write; broker removes the worker
        # on EOF. This can be called from the session registry on deletion.
        sock = self.sock
        if sock is not None:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            sock.close()

    def __exit__(self, exc_type, exc, tb):
        try:
            if exc_type is None:
                # The run is not successful until the broker confirms cleanup.
                deadline = monotonic() + 15
                self.lines.write(encode(CLOSE, MAX_REQUEST), deadline)
                if self._read(deadline)[1] != CLOSED:
                    raise SandboxError("Broker did not confirm sandbox cleanup")
        except (OSError, EOFError) as exc:
            raise SandboxError("Broker cleanup confirmation unavailable") from exc
        finally:
            self.sock.close()
