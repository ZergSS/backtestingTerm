"""Copy to tests/test_strategy.py in a managed Python project."""
from strategy import direction


def test_direction():
    assert direction(101, 100) == 1
    assert direction(99, 100) == -1
    assert direction(100, 100) == 0
