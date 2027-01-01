import asyncio
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from time import monotonic
import ssl
import os

import certifi

import httpx


class RequestPacer:
    def __init__(self, interval: float):
        self.interval = interval
        self.lock = asyncio.Lock()
        self.next_at = 0.0

    async def wait(self):
        async with self.lock:
            await asyncio.sleep(max(0, self.next_at - monotonic()))
            self.next_at = monotonic() + self.interval

    async def defer(self, seconds: float):
        async with self.lock:
            self.next_at = max(self.next_at, monotonic() + seconds)


def retry_delay(response, attempt):
    value = response.headers.get("Retry-After") if response else None
    if value:
        try:
            return max(0, float(value))
        except ValueError:
            try:
                return max(0, (parsedate_to_datetime(value) - datetime.now(UTC)).total_seconds())
            except (ValueError, TypeError):
                pass
    return float(2 ** attempt)


def is_tls_failure(error: BaseException) -> bool:
    seen = set()
    while error is not None and id(error) not in seen:
        seen.add(id(error))
        if isinstance(error, ssl.SSLError):
            return True
        message = str(error).lower()
        if any(marker in message for marker in (
            "certificate_verify_failed", "certificate verify failed",
            "certificate verification", "self-signed certificate",
            "ssl:", "tlsv1_alert",
        )):
            return True
        error = error.__cause__ or error.__context__
    return False


def retryable_transport_failure(error):
    """Retry EOF/network interruptions with the same verified TLS policy.
    Certificate failures and other TLS protocol errors fail closed.
    """
    seen=set()
    eof=False
    while error is not None and id(error) not in seen:
        seen.add(id(error))
        message=str(error).lower()
        if isinstance(error,ssl.SSLCertVerificationError) or any(x in message for x in
                ("certificate verify failed","certificate_verify_failed","certificate verification","self-signed certificate","hostname mismatch")):
            return False
        if isinstance(error,ssl.SSLEOFError) or "unexpected_eof_while_reading" in message:
            eof=True
        error=error.__cause__ or error.__context__
    return eof


def bybit_verify(default=True):
    """Optionally extend the Bybit REST trust store with an operator-approved CA."""
    bundle = os.getenv("BYBIT_CA_BUNDLE")
    if not bundle:
        return default
    try:
        context = ssl.create_default_context(cafile=certifi.where())
        context.load_verify_locations(cafile=bundle)
    except (OSError, ssl.SSLError, ValueError) as exc:
        raise ValueError("BYBIT_CA_BUNDLE is missing or invalid") from exc
    return context


class ReliableTransport(httpx.AsyncBaseTransport):
    def __init__(self, pacer: RequestPacer, verify=True, attempts=3):
        self.pacer = pacer
        self.attempts = attempts
        self.inner = httpx.AsyncHTTPTransport(verify=verify)

    async def handle_async_request(self, request):
        for attempt in range(self.attempts):
            await self.pacer.wait()
            try:
                response = await self.inner.handle_async_request(request)
            except (httpx.TimeoutException, httpx.ConnectError,
                    httpx.ReadError, httpx.RemoteProtocolError) as exc:
                if attempt + 1 == self.attempts or (is_tls_failure(exc) and not retryable_transport_failure(exc)):
                    raise
                await asyncio.sleep(2 ** attempt)
                continue
            if response.status_code not in (429, 500, 502, 503, 504):
                return response
            delay = retry_delay(response, attempt)
            if response.status_code == 429:
                await self.pacer.defer(delay)
            if attempt + 1 == self.attempts or delay > 60:
                return response
            await response.aclose()
            await asyncio.sleep(delay)
        raise RuntimeError("unreachable")

    async def aclose(self):
        await self.inner.aclose()



def permanent_download_failure(error):
    if is_tls_failure(error) and not retryable_transport_failure(error):
        return True
    seen=set()
    while error is not None and id(error) not in seen:
        seen.add(id(error))
        if isinstance(error,httpx.HTTPStatusError):
            status=error.response.status_code
            return 400<=status<500 and status not in (408,429)
        error=error.__cause__ or error.__context__
    return False
