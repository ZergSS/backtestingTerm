"""Private, bounded readiness snapshot from the trusted Docker controller.

The API reads the shared volume only. A busy broker is still ready: probing
does not consume a sandbox slot or launch strategy code. A changed image tag
requires a deliberate controller restart; never switch a running sweep's image.
"""
import json
import math
import os
from pathlib import Path
import re
from time import time
from uuid import uuid4

from app.strategies.isolated.protocol import SandboxError

HEALTH_NAME = "runner-health.json"
MAX_AGE = 20
MAX_BYTES = 4096
IMAGE_ID = re.compile(r"sha256:[a-f0-9]{64}")


def probe_image(pinned, tag, inspect):
    """Only controller calls inspect; backend never receives the Docker socket."""
    try:
        # Docker resolves the tag to the same immutable ID when it is present.
        # Inspect the pinned ID explicitly too, guarding against deleted images.
        if inspect(tag, timeout=3) != pinned:
            return "SDK runner image changed; restart python-controller when jobs are idle"
        if inspect(pinned, timeout=3) != pinned:
            return "Pinned SDK runner image unavailable; rebuild runner and restart python-controller"
    except SandboxError as exc:
        # Keep the public diagnostic actionable without exposing stderr.
        return str(exc)[:400] + "; check Docker and restart python-controller when idle"
    return None


def publish(path, pinned, error, *, now=None):
    """Atomic replacement avoids partially written status during API polls."""
    path = Path(path)
    temp = path.with_name(path.name + "." + uuid4().hex)
    try:
        with os.fdopen(os.open(temp, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "w", encoding="utf-8") as file:
            json.dump({"version": 1, "image_id": pinned, "checked_at": time() if now is None else now,
                       "error": error}, file, allow_nan=False)
        os.replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)


def health_error(path, *, now=None):
    """Fail closed on stale, missing, oversized or malformed controller status."""
    if path is None:
        return None  # explicitly supported legacy standalone broker
    try:
        with Path(path).open("rb") as file:
            raw = file.read(MAX_BYTES + 1)
        if len(raw) > MAX_BYTES:
            raise ValueError("Oversized health status")
        state = json.loads(raw)
        if (not isinstance(state, dict) or set(state) != {"version", "image_id", "checked_at", "error"}
                or type(state["version"]) is not int or state["version"] != 1
                or not isinstance(state["image_id"], str) or not IMAGE_ID.fullmatch(state["image_id"])
                or type(state["checked_at"]) not in (int, float) or not math.isfinite(state["checked_at"])
                or (state["error"] is not None and
                    (not isinstance(state["error"], str) or not 1 <= len(state["error"]) <= 800))):
            raise ValueError("Invalid health status")
        age = (time() if now is None else now) - state["checked_at"]
        if not -2 <= age <= MAX_AGE:
            return "Python controller readiness is stale; check python-controller logs"
        return state["error"]
    except (OSError, ValueError, TypeError, RecursionError, OverflowError):
        return "Python controller readiness unavailable; check python-controller logs"


def monitor(path, pinned, tag, inspect, stopping):
    while not stopping.is_set():
        error = probe_image(pinned, tag, inspect)
        if stopping.is_set():
            break
        publish(path, pinned, error)
        stopping.wait(5)
