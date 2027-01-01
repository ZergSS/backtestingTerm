import asyncio
from time import monotonic
from typing import Literal
from uuid import uuid4

from pydantic import AwareDatetime, BaseModel, Field

from app.models.market import Exchange, Timeframe
from app.replay.engine import ReplayEngine


from app.history_period import history_deadline as replay_deadline


class CreateReplay(BaseModel):
    exchange: Exchange
    market: str
    symbol: str
    timeframe: Timeframe
    start: AwareDatetime
    end: AwareDatetime
    speed: float = Field(default=60, ge=0.1, le=3600)
    skip_gaps: bool = False
    archive_dataset_id: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")


class ReplayCommand(BaseModel):
    action: Literal["play", "pause", "stop", "step", "step_bar", "seek", "speed", "timeframe", "skip_gaps"]
    enabled: bool | None = None
    position: AwareDatetime | None = None
    speed: float | None = Field(default=None, ge=0.1, le=3600)
    timeframe: Timeframe | None = None


class SessionRegistry:
    def __init__(self, limit=4, ttl=1800):
        self.limit = limit
        self.ttl = ttl
        self.sessions: dict[str, tuple[ReplayEngine, float]] = {}
        self.loading = 0

    def prune(self):
        now = monotonic()
        for key, (_, touched) in list(self.sessions.items()):
            if now - touched >= self.ttl:
                self.delete(key)

    def reserve(self):
        self.prune()
        if len(self.sessions) + self.loading >= self.limit:
            raise RuntimeError("Too many replay sessions")
        self.loading += 1

    def add(self, engine):
        key = uuid4().hex
        self.sessions[key] = (engine, monotonic())
        return key

    def get(self, key):
        self.prune()
        engine, _ = self.sessions[key]
        self.sessions[key] = (engine, monotonic())
        return engine

    def delete(self, key):
        item=self.sessions.pop(key, None)
        if item:
            item[0].abort_remote()
            if item[0].buffer_task is not None:
                item[0].buffer_task.cancel()

    async def close_all(self):
        tasks=[engine.buffer_task for engine,_ in self.sessions.values() if engine.buffer_task is not None]
        for key in list(self.sessions):
            self.delete(key)
        if tasks:
            await asyncio.gather(*tasks,return_exceptions=True)


def apply_command(engine: ReplayEngine, command: ReplayCommand):
    match command.action:
        case "skip_gaps":
            if command.enabled is None:
                raise ValueError("enabled required")
            return engine.set_skip_gaps(command.enabled)
        case "seek":
            if command.position is None:
                raise ValueError("position required")
            return engine.seek(command.position)
        case "speed":
            if command.speed is None:
                raise ValueError("speed required")
            return engine.set_speed(command.speed)
        case "timeframe":
            if command.timeframe is None:
                raise ValueError("timeframe required")
            return engine.set_timeframe(command.timeframe)
        case "play":
            return engine.play()
        case "pause":
            return engine.pause()
        case "stop":
            return engine.stop()
        case "step_bar":
            return engine.step_bar()
        case "step":
            return engine.step()
    raise ValueError("Unsupported command")

async def engine_call(engine, operation, *args, **kwargs):
    """Run isolated IPC outside the event loop, still under the session lock.
    Cancellation of a caller must not release the lock while a worker mutates
    its engine. Deletion/expiry independently aborts the remote channel.
    """
    if engine.remote_runtime is None:
        return operation(*args, **kwargs)
    task = asyncio.create_task(asyncio.to_thread(operation, *args, **kwargs))
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        await asyncio.gather(task, return_exceptions=True)
        raise
