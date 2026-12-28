from fastapi.testclient import TestClient

from app.main import app


def test_health():
    with TestClient(app) as client:
        assert client.get("/api/health").json() == {"status": "ok"}


def test_market_options():
    with TestClient(app) as client:
        data = client.get("/api/market/options").json()
        assert data["exchanges"] == ["bybit", "moex"]
        assert data["timeframes"] == ["30s", "1m", "5m", "15m", "30m", "1h", "4h", "1d", "1w", "1M"]


def test_indicator_endpoint_closed_candle_and_null_warmup():
    payload = {
        "exchange": "bybit", "as_of": "2025-12-01T00:01:00Z",
        "bars": [{"open_time": "2025-12-01T00:00:00Z", "close_time": "2025-12-01T00:01:00Z",
                  "open": 10, "high": 12, "low": 9, "close": 11, "volume": 5}],
        "indicators": [{"id": "s1", "kind": "sma", "period": 1},
                       {"id": "s2", "kind": "sma", "period": 2}],
    }
    with TestClient(app) as client:
        response = client.post("/api/indicators/calculate", json=payload)
        assert response.status_code == 200
        data = response.json()
        assert data["bars"] == 1
        assert data["indicators"]["s1"]["lines"]["value"] == [11]
        assert data["indicators"]["s2"]["lines"]["value"] == [None]
        payload["as_of"] = "2025-12-01T00:00:59Z"
        assert client.post("/api/indicators/calculate", json=payload).status_code == 422


def test_invalid_indicator_calculation_returns_422():
    payload = {
        "exchange": "moex", "as_of": "2025-12-01T00:01:00Z",
        "bars": [{"open_time": "2025-12-01T00:00:00Z", "close_time": "2025-12-01T00:01:00Z",
                  "open": 0, "high": 1, "low": -1, "close": 0, "volume": 5}],
        "indicators": [{"id": "v", "kind": "volatility"}],
    }
    with TestClient(app) as client:
        response = client.post("/api/indicators/calculate", json=payload)
        assert response.status_code == 422
        assert "positive close" in response.json()["detail"]
