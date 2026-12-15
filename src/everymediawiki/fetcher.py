"""Async HTTP for checking monitored wikis, polite to every host.

* **Per-host and per-IP limits.** Each request holds a slot on its host and on
  the IP address the host resolves to: one request at a time per key, at least
  ``interval`` seconds apart. The IP key keeps farms (Miraheze, wikibase.cloud,
  Wikimedia) from getting bursts even when their wikis use many custom domains.
* **DNS pre-check.** Hosts are resolved first (cached per run); a host that does
  not resolve fails without a request.
* **Back-off.** 429 and 503 are retried after ``Retry-After`` (capped), and the
  host is cooled down for every other request too. Other failures are not
  retried within a run: the schedule retries the wiki later.
* **Limits.** At most ``concurrency`` requests in flight overall; timeouts, a
  response size cap, an identifying User-Agent; GET only.
"""

from __future__ import annotations

import asyncio
import json
import socket
import time
from collections import defaultdict
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlsplit

import httpx

from .http import parse_retry_after

Resolver = Callable[[str], Awaitable[list[str]]]


class FetchFailure(Exception):
    """A request that did not produce a usable answer. ``kind`` is a short stable label."""

    def __init__(self, kind: str, detail: str = "", status: int | None = None):
        super().__init__(f"{kind}: {detail}" if detail else kind)
        self.kind = kind
        self.detail = detail
        self.status = status


@dataclass
class Response:
    url: str
    status: int
    content: bytes
    headers: httpx.Headers = field(default_factory=httpx.Headers)

    def json(self) -> Any:
        try:
            return json.loads(self.content.decode("utf-8-sig"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise FetchFailure("invalid_json", str(exc)[:200], self.status) from exc

    def text(self) -> str:
        return self.content.decode("utf-8", errors="replace")


class KeyLimiter:
    """One holder per key at a time, and at least ``interval`` seconds between holders."""

    def __init__(self, interval: float, clock: Callable[[], float] = time.monotonic):
        self.interval = interval
        self._clock = clock
        self._locks: dict[str, asyncio.Lock] = defaultdict(asyncio.Lock)
        self._next: dict[str, float] = {}

    @asynccontextmanager
    async def slot(self, keys: list[str]) -> AsyncIterator[None]:
        keys = sorted(set(keys))  # a fixed order, so two tasks never wait on each other
        async with AsyncExitStack() as stack:
            for key in keys:
                await stack.enter_async_context(self._locks[key])
            while True:
                wait = max((self._next.get(k, 0.0) for k in keys), default=0.0) - self._clock()
                if wait <= 0:
                    break
                await asyncio.sleep(wait)
            try:
                yield
            finally:
                ready = self._clock() + self.interval
                for key in keys:
                    self._next[key] = max(self._next.get(key, 0.0), ready)

    def cool_down(self, keys: list[str], seconds: float) -> None:
        until = self._clock() + seconds
        for key in keys:
            self._next[key] = max(self._next.get(key, 0.0), until)


async def system_resolver(host: str) -> list[str]:
    loop = asyncio.get_running_loop()
    infos = await loop.getaddrinfo(host, None, type=socket.SOCK_STREAM)
    return sorted({info[4][0] for info in infos})


class WikiFetcher:
    def __init__(
        self,
        user_agent: str,
        *,
        interval: float = 1.0,
        concurrency: int = 50,
        timeout: float = 20.0,
        max_bytes: int = 5_000_000,
        dns_precheck: bool = True,
        resolver: Resolver = system_resolver,
        max_retries: int = 2,
        max_retry_after: float = 120.0,
        transport: httpx.AsyncBaseTransport | None = None,
    ):
        self.max_bytes = max_bytes
        self.dns_precheck = dns_precheck
        self.max_retries = max_retries
        self.max_retry_after = max_retry_after
        self.limiter = KeyLimiter(interval)
        # Taken only once a host/IP slot is held, so wikis queued behind a busy
        # farm don't occupy the global capacity.
        self._inflight = asyncio.Semaphore(concurrency)
        self._resolver = resolver
        self._dns: dict[str, list[str] | FetchFailure] = {}
        self._dns_locks: dict[str, asyncio.Lock] = defaultdict(asyncio.Lock)
        self._client = httpx.AsyncClient(
            headers={"User-Agent": user_agent, "Accept-Encoding": "gzip"},
            timeout=timeout,
            follow_redirects=True,
            max_redirects=5,
            transport=transport,
        )

    async def aclose(self) -> None:
        await self._client.aclose()

    async def resolve(self, host: str) -> list[str]:
        async with self._dns_locks[host]:
            if host not in self._dns:
                try:
                    ips = await self._resolver(host)
                    self._dns[host] = ips if ips else FetchFailure("dns", f"{host} has no addresses")
                except (OSError, UnicodeError) as exc:
                    self._dns[host] = FetchFailure("dns", f"{host}: {exc}")
        result = self._dns[host]
        if isinstance(result, FetchFailure):
            raise result
        return result

    async def _keys(self, url: str) -> list[str]:
        host = (urlsplit(url).hostname or "").lower()
        if not host:
            raise FetchFailure("bad_url", url)
        keys = [f"host:{host}"]
        if self.dns_precheck:
            keys.append(f"ip:{(await self.resolve(host))[0]}")
        return keys

    async def get(self, url: str, params: dict[str, Any] | None = None) -> Response:
        response = await self.fetch(url, params)
        if response.status >= 400:
            raise FetchFailure("http", f"HTTP {response.status}", response.status)
        return response

    async def fetch(self, url: str, params: dict[str, Any] | None = None) -> Response:
        """Like :meth:`get`, but an HTTP error status is returned, not raised: a 403 is an answer too."""
        keys = await self._keys(url)
        for attempt in range(self.max_retries + 1):
            async with self.limiter.slot(keys), self._inflight:
                response = await self._get_once(url, params)
            if response.status in (429, 503) and attempt < self.max_retries:
                wait = parse_retry_after(response.headers.get("Retry-After"))
                wait = min(self.max_retry_after, wait if wait is not None else 10.0 * 2**attempt)
                self.limiter.cool_down(keys, wait)
                continue
            break
        return Response(str(response.url), response.status, response.content, response.headers)

    async def _get_once(self, url: str, params: dict[str, Any] | None) -> _Raw:
        try:
            async with self._client.stream("GET", url, params=params) as r:
                chunks, size = [], 0
                async for chunk in r.aiter_bytes():
                    size += len(chunk)
                    if size > self.max_bytes:
                        raise FetchFailure("too_large", f"over {self.max_bytes} bytes", r.status_code)
                    chunks.append(chunk)
                return _Raw(r.url, r.status_code, r.headers, b"".join(chunks))
        except httpx.ProxyError as exc:
            raise FetchFailure("proxy", str(exc)[:200]) from exc
        except httpx.TimeoutException as exc:
            raise FetchFailure("timeout", type(exc).__name__) from exc
        except httpx.ConnectError as exc:
            text = str(exc)
            kind = "tls" if "SSL" in text or "certificate" in text.lower() else "connect"
            raise FetchFailure(kind, text[:200]) from exc
        except httpx.TooManyRedirects as exc:
            raise FetchFailure("redirects", str(exc)[:200]) from exc
        except httpx.HTTPError as exc:
            raise FetchFailure("transport", f"{type(exc).__name__}: {exc}"[:200]) from exc


@dataclass
class _Raw:
    url: Any
    status: int
    headers: httpx.Headers
    content: bytes
