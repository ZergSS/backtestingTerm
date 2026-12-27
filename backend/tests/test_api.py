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
