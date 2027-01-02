from datetime import UTC, datetime, timedelta

import pytest

from app.models.market import Candle
from app.technical import (
    CumulativeDeltaEstimate, VolumeDeltaEstimate, cumulative_delta_estimate,
    volume_delta_estimate,
)
from app.technical.api import IndicatorRequest, calculate_indicators
from test_strategy_workbench import definition, inputs, run_visual

START = datetime(2025, 12, 1, tzinfo=UTC)
MIN = timedelta(minutes=1)


def bar(i, op, high, low, close, volume=100):
    return Candle(open_time=START+i*MIN, close_time=START+(i+1)*MIN,
                  open=op, high=high, low=low, close=close, volume=volume)


@pytest.fixture
def rows():
    return [bar(0, 10, 14, 10, 12), bar(1, 13, 14, 10, 10),
            bar(2, 12, 14, 10, 12), bar(3, 10, 10, 10, 10),
            bar(4, 10, 14, 10, 14, 0), bar(5, 10, 12, 10, 12)]


def test_delta_proxy_and_cumulative(rows):
    assert volume_delta_estimate(rows) == [50, -75, 0, 0, 0, 100]
    assert cumulative_delta_estimate(rows) == [50, -25, -25, -25, -25, 75]
    assert cumulative_delta_estimate(rows, lambda b: b.open_time.minute//2) == [50, -25, 0, 0, 0, 100]
    assert cumulative_delta_estimate([]) == []
    state = CumulativeDeltaEstimate()
    assert state.update(10, 14, 10, 12, 100) == 50
    assert state.update(13, 14, 10, 10, 100) == -25


@pytest.mark.parametrize("args", [(9, 14, 10, 12, 100), (10, 14, 10, 15, 100),
                                  (10, 14, 10, 12, -1), (10, 14, 10, 12, float("nan"))])
def test_invalid_delta_inputs(args):
    with pytest.raises(ValueError):
        VolumeDeltaEstimate().update(*args)


@pytest.mark.parametrize("exchange", ["bybit", "moex"])
def test_api_core_prefix_and_closed_only(rows, exchange):
    def calculate(bars, as_of):
        body = IndicatorRequest(exchange=exchange, bars=bars, as_of=as_of, indicators=[
            {"kind": "delta_estimate", "id": "d"}, {"kind": "cvd_estimate", "id": "c"},
        ])
        result = calculate_indicators(body)["indicators"]
        return result["d"]["lines"]["value"], result["c"]["lines"]["value"]
    assert calculate(rows, START+6*MIN) == (volume_delta_estimate(rows), cumulative_delta_estimate(rows))
    assert calculate(rows[:3], START+3*MIN) == ([50, -75, 0], [50, -25, -25])
    with pytest.raises(ValueError):
        calculate(rows, START+5*MIN)


def test_visual_strategy_delta_entry_cvd_exit_with_warmup():
    rows = [bar(-1, 10, 12, 10, 12), bar(0, 10, 12, 10, 12),
            bar(1, 10, 12, 10, 12), bar(2, 12, 12, 10, 10, 400),
            bar(3, 10, 10, 10, 10)]
    def rule(key, op):
        return {"conditions": [{"left": {"kind": "indicator", "indicator_id": key},
                               "operator": op, "right": {"kind": "constant", "value": 0}}]}
    cfg = definition(indicators=[{"id": "d", "kind": "delta_estimate"},
                                {"id": "c", "kind": "cvd_estimate"}],
                     long_entry=rule("d", "gt"), long_exit=rule("c", "lt"))
    report = run_visual(inputs(rows), cfg)
    assert len(report.orders) == 1
    assert len(report.trades) == 1
    assert report.orders[0]["created_at"] == START+MIN
    assert report == run_visual(inputs(rows), cfg)


def test_http_delta_indicator_endpoint(rows):
    from fastapi.testclient import TestClient
    from app.main import app

    body = IndicatorRequest(exchange="bybit", bars=rows, as_of=START+6*MIN,
                            indicators=[{"kind": "delta_estimate", "id": "delta"},
                                        {"kind": "cvd_estimate", "id": "cvd"}])
    with TestClient(app) as client:
        response = client.post("/api/indicators/calculate", json=body.model_dump(mode="json"))
        assert response.status_code == 200, response.text
        result = response.json()["indicators"]
        assert result["delta"]["lines"]["value"] == [50, -75, 0, 0, 0, 100]
        assert result["cvd"]["lines"]["value"] == [50, -25, -25, -25, -25, 75]
