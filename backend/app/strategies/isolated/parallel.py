"""Operator-owned sandbox concurrency limit, shared by backend and controller."""
import os

MAX_PARALLEL_WORKERS = 8


def runner_slots():
    value = os.getenv("STRATEGY_MAX_PARALLEL", "1")
    if value not in {str(n) for n in range(1, MAX_PARALLEL_WORKERS + 1)}:
        raise ValueError("STRATEGY_MAX_PARALLEL must be an integer from 1 to 8")
    return int(value)
