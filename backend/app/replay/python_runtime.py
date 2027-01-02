"""One persistent isolated SDK instance for one Replay session."""
from threading import Event
from time import monotonic

from app.strategies.isolated.broker import REPLAY_TOTAL_SECONDS
from app.strategies.isolated.broker_client import BrokerSandbox
from app.strategies.isolated.host import RemoteStrategy
from app.strategies.isolated.protocol import SandboxError


def replay_socket(service):
    path = getattr(service, "broker_socket", None)
    if path is None:
        return None
    return path.with_name("replay.sock")


def replay_python_available(service):
    path = replay_socket(service)
    try:
        return path is not None and path.is_socket() and (
            not hasattr(service,"broker_health_error") or service.broker_health_error() is None)
    except OSError:
        return False


class ReplayPythonRuntime:
    def __init__(self, path, draft):
        self.cancelled = Event()
        self.sandbox = BrokerSandbox(path, cancelled=self.cancelled.is_set,
                                     total_seconds=REPLAY_TOTAL_SECONDS,
                                     profile_image=draft.environment_image)
        self.draft = draft
        self.last_exchange = monotonic()
        self.closed = False

    def open(self, environment):
        self.sandbox.__enter__()
        self.last_exchange = monotonic()
        return RemoteStrategy(environment, self.sandbox, self.draft.source,
                              self.draft.python_parameters())

    def check(self):
        if self.closed or self.cancelled.is_set() or monotonic() >= self.sandbox.deadline:
            raise SandboxError("Python Replay session expired")
        if monotonic() - self.last_exchange >= 10:
            self.sandbox.ping()
            self.last_exchange = monotonic()

    def finish(self):
        if not self.closed:
            self.closed = True
            self.sandbox.__exit__(None, None, None)

    def abort(self):
        self.cancelled.set()
        self.closed = True
        self.sandbox.abort()
