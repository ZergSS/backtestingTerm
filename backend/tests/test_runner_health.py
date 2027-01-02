"""Read-only controller readiness independent of occupied sandbox slots."""
import asyncio
import json
from pathlib import Path
import subprocess
from unittest.mock import patch

import httpx
import pytest
from fastapi import FastAPI

from app.strategies.http import router
from app.strategies.isolated.health import health_error, probe_image, publish
from app.strategies.isolated.protocol import SandboxError
from app.strategies.isolated.transport import DEFAULT_IMAGE, inspect_image_id
from app.strategies.service import StrategyService

PIN = "sha256:" + "a"*64
NEW = "sha256:" + "b"*64


def test_probe_refuses_tag_change_and_missing_pinned_image():
    def same(image, *, timeout):
        assert timeout == 3
        return PIN
    assert probe_image(PIN, DEFAULT_IMAGE, same) is None
    assert "changed" in probe_image(PIN, DEFAULT_IMAGE, lambda image, **kw: NEW)
    def missing(image, **kw):
        if image == PIN:
            raise SandboxError("Runner image missing")
        return PIN
    assert "restart python-controller" in probe_image(PIN, DEFAULT_IMAGE, missing)


def test_health_file_fails_closed(tmp_path):
    path = tmp_path/"runner-health.json"
    assert health_error(None) is None
    assert "unavailable" in health_error(path)
    publish(path, PIN, None, now=100)
    assert health_error(path, now=110) is None
    assert "stale" in health_error(path, now=121)
    assert "stale" in health_error(path, now=90)
    publish(path, PIN, "image changed", now=100)
    assert health_error(path, now=100) == "image changed"
    assert path.stat().st_mode & 0o777 == 0o600
    path.write_text(json.dumps({"version":1,"image_id":PIN,"checked_at":float("nan"),"error":None}))
    assert "unavailable" in health_error(path, now=100)
    path.write_bytes(b"x"*4097)
    assert "unavailable" in health_error(path)


def test_docker_inspection_diagnostics_no_stderr_leak():
    command = ["docker", "image", "inspect"]
    with patch("app.strategies.isolated.transport.subprocess.run",
               side_effect=subprocess.CalledProcessError(1,command,stderr=b"private token")):
        with pytest.raises(SandboxError, match="Runner image .*exit 1") as error:
            inspect_image_id(PIN)
        assert "private token" not in str(error.value)
    with patch("app.strategies.isolated.transport.subprocess.run",
               side_effect=subprocess.TimeoutExpired(command,3)):
        with pytest.raises(SandboxError, match="timed out after 3s"):
            inspect_image_id(PIN,timeout=3)


def test_managed_capability_rejects_stale_or_changed_image(tmp_path):
    async def exercise():
        broker, replay = tmp_path/"runner.sock", tmp_path/"replay.sock"
        health = tmp_path/"runner-health.json"
        # Simulate socket existence without requiring AF_UNIX privileges.
        with patch.object(Path,"is_socket",lambda path: path in (broker,replay)):
            service=StrategyService(None,None,broker_socket=broker,broker_health=health)
            app=FastAPI()
            app.state.strategy_service=service
            app.include_router(router)
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url="http://test") as client:
                async def capabilities():
                    return (await client.get("/api/strategies/capabilities")).json()
                assert not (await capabilities())["python_enabled"]
                publish(health,PIN,None)
                info=await capabilities()
                assert info["python_enabled"] and info["python_replay_enabled"] and info["python_error"] is None
                publish(health,PIN,"SDK runner image changed; restart python-controller")
                info=await capabilities()
                assert not info["python_enabled"] and not info["python_replay_enabled"]
                assert "image changed" in info["python_error"]
                publish(health,NEW,None)
                assert (await capabilities())["python_enabled"]
    asyncio.run(exercise())
