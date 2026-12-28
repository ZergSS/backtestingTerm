from datetime import UTC, datetime
import asyncio

import httpx

from app.models.market import Timeframe
from app.providers.bybit import BybitProvider, candle_end


def test_month_boundary():
    assert candle_end(datetime(2024, 12, 1, tzinfo=UTC), Timeframe.MONTH) == datetime(
        2025, 1, 1, tzinfo=UTC
    )


def test_closed_candles_sorted():
    async def run():
        def handler(request):
            assert request.url.params["interval"] == "1"
            return httpx.Response(200, json={"retCode": 0, "result": {"list": [
                ["1704067320000", "2", "3", "1", "2", "10", "20"],
                ["1704067260000", "2", "3", "1", "2", "10", "20"],
                ["1704067200000", "2", "3", "1", "2", "10", "20"],
            ]}})
        async with httpx.AsyncClient(
            base_url="https://api.bybit.com", transport=httpx.MockTransport(handler)
        ) as client:
            candles = await BybitProvider(client).get_candles(
                "linear", "BTCUSDT", Timeframe.M1,
                datetime(2024, 1, 1, tzinfo=UTC),
                datetime(2024, 1, 1, 0, 2, tzinfo=UTC),
            )
        assert len(candles) == 2
        assert candles[0].open_time < candles[1].open_time
        assert candles[-1].close_time == datetime(2024, 1, 1, 0, 2, tzinfo=UTC)
    asyncio.run(run())


def test_history_over_100_pages(monkeypatch):
    from datetime import timedelta

    monkeypatch.setattr("app.providers.bybit.KLINE_PAGE_SIZE", 2)
    start = datetime(2024, 1, 1, tzinfo=UTC)
    end = start + timedelta(minutes=202)
    calls = 0

    async def run():
        def handler(request):
            nonlocal calls
            calls += 1
            upper = int(request.url.params["end"])
            lower = int(request.url.params["start"])
            newest = upper // 60000 * 60000
            rows = [
                [str(ts), "2", "3", "1", "2", "10", "20"]
                for ts in (newest, newest - 60000) if ts >= lower
            ]
            return httpx.Response(200, json={"retCode": 0, "result": {"list": rows}})

        async with httpx.AsyncClient(
            base_url="https://api.bybit.com", transport=httpx.MockTransport(handler)
        ) as client:
            candles = await BybitProvider(client).get_candles(
                "linear", "BTCUSDT", Timeframe.M1, start, end,
            )
        assert len(candles) == 202
        assert candles[0].open_time == start
        assert candles[-1].close_time == end

    asyncio.run(run())
    assert calls == 101


def test_http_and_payload_diagnostics():
    import pytest
    from app.providers.base import ProviderError

    cases = [
        (403, {"secret": "DO_NOT_EXPOSE"}, "Bybit HTTP 403"),
        (429, {}, "Bybit HTTP 429"),
        (503, {}, "Bybit HTTP 503"),
        (200, {"retCode": 10006, "retMsg": "DO_NOT_EXPOSE"}, "Bybit error 10006"),
        (200, {"retCode": "0"}, "missing/invalid retCode"),
        (200, {"retCode": 0, "result": []}, "missing/invalid result"),
        (200, ["DO_NOT_EXPOSE"], "missing/invalid retCode"),
    ]

    async def run():
        for status, payload, expected in cases:
            async with httpx.AsyncClient(
                base_url="https://api.bybit.com",
                transport=httpx.MockTransport(lambda r: httpx.Response(status, json=payload)),
            ) as client:
                with pytest.raises(ProviderError, match=expected) as caught:
                    await BybitProvider(client)._get("/v5/market/kline", {"secret": "DO_NOT_EXPOSE"})
                assert "endpoint=api.bybit.com/v5/market/kline" in str(caught.value)
                assert "DO_NOT_EXPOSE" not in str(caught.value)
        async with httpx.AsyncClient(
            base_url="https://api.bybit.com",
            transport=httpx.MockTransport(lambda r: httpx.Response(200, text="DO_NOT_EXPOSE")),
        ) as client:
            with pytest.raises(ProviderError, match="Bybit invalid JSON") as caught:
                await BybitProvider(client)._get("/v5/market/kline", {})
            assert "DO_NOT_EXPOSE" not in str(caught.value)

    asyncio.run(run())


def test_network_diagnostics():
    import ssl
    import pytest
    from app.providers.base import ProviderError

    def tls_failure(request):
        try:
            raise ssl.SSLCertVerificationError("certificate verify failed DO_NOT_EXPOSE")
        except ssl.SSLError as exc:
            raise httpx.ConnectError("DO_NOT_EXPOSE", request=request) from exc

    def timeout(request):
        raise httpx.ReadTimeout("DO_NOT_EXPOSE", request=request)

    async def run():
        for handler, expected in [(tls_failure, "TLS/certificate verification failure"),
                                  (timeout, "ReadTimeout")]:
            async with httpx.AsyncClient(
                base_url="https://api.bybit.com", transport=httpx.MockTransport(handler),
            ) as client:
                with pytest.raises(ProviderError, match=expected) as caught:
                    await BybitProvider(client)._get("/v5/market/kline", {})
                assert "endpoint=api.bybit.com/v5/market/kline" in str(caught.value)
                assert "DO_NOT_EXPOSE" not in str(caught.value)

    asyncio.run(run())
