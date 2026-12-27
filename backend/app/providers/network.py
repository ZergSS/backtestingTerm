import asyncio
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from time import monotonic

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
            except (httpx.TimeoutException, httpx.ReadError, httpx.RemoteProtocolError):
                if attempt + 1 == self.attempts:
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
