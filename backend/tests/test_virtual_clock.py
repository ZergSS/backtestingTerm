from datetime import UTC, datetime, timedelta, timezone

import pytest

from app.replay.clock import ClockState, VirtualClock


class FakeTime:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


def setup_clock(speed=1.0):
    source = FakeTime()
    start = datetime(2024, 1, 1, tzinfo=UTC)
    end = start + timedelta(hours=1)
    return VirtualClock(start, end, speed, source), source, start, end


def test_play_pause_resume_and_speed():
    clock, source, start, _ = setup_clock()
    assert clock.snapshot().state == ClockState.PAUSED
    clock.play()
    source.advance(10)
    assert clock.snapshot().current == start + timedelta(seconds=10)
    clock.set_speed(60)
    source.advance(5)
    assert clock.pause().current == start + timedelta(seconds=310)
    source.advance(100)
    assert clock.snapshot().current == start + timedelta(seconds=310)
    clock.play()
    source.advance(2)
    assert clock.snapshot().current == start + timedelta(seconds=430)


def test_finish_stop_restart():
    clock, source, start, end = setup_clock(3600)
    clock.play()
    source.advance(100)
    snapshot = clock.snapshot()
    assert snapshot.current == end
    assert snapshot.state == ClockState.FINISHED
    assert clock.play().state == ClockState.FINISHED
    assert clock.stop().current == start
    assert clock.snapshot().state == ClockState.STOPPED
    assert clock.play().state == ClockState.PLAYING


def test_seek_step_and_timezone():
    clock, _, start, end = setup_clock()
    target = (start + timedelta(minutes=10)).astimezone(timezone(timedelta(hours=3)))
    snapshot = clock.seek(target)
    assert snapshot.current == start + timedelta(minutes=10)
    assert snapshot.current.tzinfo == UTC
    assert clock.step().current == start + timedelta(minutes=11)
    assert clock.step(timedelta(days=1)).current == end
    assert clock.snapshot().state == ClockState.FINISHED


@pytest.mark.parametrize("speed", [0, -1, float("nan"), float("inf"), 3601])
def test_invalid_speed(speed):
    clock, _, _, _ = setup_clock()
    with pytest.raises(ValueError):
        clock.set_speed(speed)


def test_invalid_seek_and_step():
    clock, _, start, end = setup_clock()
    for target in [start - timedelta(seconds=1), end + timedelta(seconds=1),
                   start.replace(tzinfo=None)]:
        with pytest.raises(ValueError):
            clock.seek(target)
    with pytest.raises(ValueError):
        clock.step(timedelta(0))
    clock.play()
    with pytest.raises(RuntimeError):
        clock.step()


def test_sampling_frequency_does_not_change_position():
    clock, source, start, _ = setup_clock(60)
    clock.play()
    for _ in range(10):
        source.advance(0.25)
        clock.snapshot()
    assert clock.snapshot().current == start + timedelta(seconds=150)


@pytest.mark.parametrize("speed", [120, 180])
def test_intermediate_replay_speeds(speed):
    clock, source, start, _ = setup_clock(60)
    clock.play()
    source.advance(1)
    clock.set_speed(speed)
    source.advance(2)
    assert clock.snapshot().current == start + timedelta(seconds=60 + 2 * speed)
