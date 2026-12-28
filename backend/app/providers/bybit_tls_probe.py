"""Read-only TLS/REST diagnostic available in the runtime Docker image."""
import asyncio
import os
import ssl
import sys

import certifi
import httpx

from app.providers.network import ReliableTransport, RequestPacer, bybit_verify, is_tls_failure


def describe_error(exc):
    if isinstance(exc, ValueError) and str(exc) == "BYBIT_CA_BUNDLE is missing or invalid":
        return str(exc)
    seen = set()
    cause = exc
    while cause is not None and id(cause) not in seen:
        seen.add(id(cause))
        if isinstance(cause, ssl.SSLCertVerificationError):
            return f"TLS verification failed: code={getattr(cause, 'verify_code', 'unknown')}, {getattr(cause, 'verify_message', 'unknown')}"
        cause = cause.__cause__ or cause.__context__
    if is_tls_failure(exc):
        return "TLS failure (no verification code available)"
    return type(exc).__name__


async def probe(label, context_factory):
    try:
        verify = context_factory()
        async with httpx.AsyncClient(
            base_url="https://api.bybit.com", timeout=15,
            transport=ReliableTransport(RequestPacer(0), verify=verify, attempts=1),
        ) as client:
            response = await client.get("/v5/market/kline", params={
                "category": "linear", "symbol": "BTCUSDT", "interval": "1",
                "start": 1764547200000, "end": 1764547259999, "limit": 1,
            })
        status = f"HTTP {response.status_code}"
        if not response.is_success:
            print(f"{label}: {status}")
            return False
        data = response.json()
        code = data.get("retCode") if isinstance(data, dict) else None
        if type(code) is not int:
            print(f"{label}: {status}, invalid retCode")
            return False
        result = data.get("result")
        rows = result.get("list") if isinstance(result, dict) else None
        count = len(rows) if isinstance(rows, list) else 0
        print(f"{label}: {status}, retCode={code}, candles={count}")
        return code == 0 and count > 0
    except Exception as exc:
        print(f"{label}: {describe_error(exc)}")
        return False


async def run():
    print(f"Python {sys.version.split()[0]}, {ssl.OPENSSL_VERSION}, certifi {certifi.__version__}")
    for name in ("SSL_CERT_FILE", "SSL_CERT_DIR", "BYBIT_CA_BUNDLE", "HTTPS_PROXY", "ALL_PROXY"):
        print(f"{name}: {'set' if os.getenv(name) else 'not set'}")
    configured = await probe("service configuration", bybit_verify)
    await probe("certifi", lambda: ssl.create_default_context(cafile=certifi.where()))
    await probe("system CA", ssl.create_default_context)
    return 0 if configured else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(run()))
