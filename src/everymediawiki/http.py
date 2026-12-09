"""A polite, synchronous HTTP client for reading wiki directories.

* identifies itself with a descriptive User-Agent;
* waits at least ``min_interval`` seconds between requests to the same host;
* retries 429, 5xx, timeouts, connection errors and MediaWiki ``ratelimited``
  or ``maxlag`` errors with exponential backoff, honouring ``Retry-After``;
* reads only: there is no method that sends anything but GET.
"""

from __future__ import annotations

import email.utils
import json
import logging
import random
import time
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlsplit

import httpx

log = logging.getLogger(__name__)

RETRY_STATUSES = frozenset({429, 500, 502, 503, 504})
RETRY_API_ERRORS = frozenset({"ratelimited", "maxlag"})


class FetchError(RuntimeError):
    """A request failed for good (after retries, or with a non-retryable error)."""

    def __init__(self, message: str, *, url: str, status: int | None = None):
        super().__init__(message)
        self.url = url
        self.status = status


def parse_retry_after(value: str | None, now: datetime | None = None) -> float | None:
    """Seconds to wait from a ``Retry-After`` header (delta-seconds or HTTP date)."""
    if not value:
        return None
    value = value.strip()
    if value.isdigit():
        return float(value)
    try:
        when = email.utils.parsedate_to_datetime(value)
    except (TypeError, ValueError):
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=UTC)
    return max(0.0, (when - (now or datetime.now(UTC))).total_seconds())


class PoliteClient:
    def __init__(
        self,
        user_agent: str,
        *,
        min_interval: float = 1.0,
        timeout: float = 30.0,
        max_retries: int = 5,
        backoff_base: float = 2.0,
        max_backoff: float = 300.0,
        transport: httpx.BaseTransport | None = None,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
    ):
        self.min_interval = min_interval
        self.max_retries = max_retries
        self.backoff_base = backoff_base
        self.max_backoff = max_backoff
        self._sleep = sleep
        self._clock = clock
        self._last_request: dict[str, float] = {}
        self._client = httpx.Client(
            headers={"User-Agent": user_agent, "Accept-Encoding": "gzip"},
            timeout=timeout,
            follow_redirects=True,
            transport=transport,
        )

    def close(self) -> None:
        self._client.close()

    def __enter__(self) -> PoliteClient:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def _throttle(self, host: str) -> None:
        last = self._last_request.get(host)
        if last is not None:
            wait = self.min_interval - (self._clock() - last)
            if wait > 0:
                self._sleep(wait)
        self._last_request[host] = self._clock()

    def _backoff(self, attempt: int, retry_after: float | None) -> float:
        """The wait before retry ``attempt + 1``: exponential, and never less than ``Retry-After``.

        A short ``Retry-After`` is a floor, not the whole wait: a host that keeps
        answering 429 with ``Retry-After: 1`` would otherwise be retried every
        second until the client gives up.
        """
        delay = self.backoff_base * (2**attempt) * random.uniform(0.8, 1.2)
        if retry_after is not None:
            delay = max(delay, retry_after)
        return min(self.max_backoff, max(delay, self.min_interval))

    def get_json(
        self,
        url: str,
        params: Mapping[str, Any] | None = None,
        headers: Mapping[str, str] | None = None,
    ) -> Any:
        """GET a JSON body, retrying MediaWiki ``ratelimited``/``maxlag`` errors too."""
        return self._get(url, params, headers, _decode_json)

    def get_text(
        self,
        url: str,
        params: Mapping[str, Any] | None = None,
        headers: Mapping[str, str] | None = None,
    ) -> str:
        """GET a text body such as an HTML page, with the same pacing and retries."""
        return self._get(url, params, headers, lambda response: (response.text, None))

    def _get(
        self,
        url: str,
        params: Mapping[str, Any] | None,
        headers: Mapping[str, str] | None,
        decode: Callable[[httpx.Response], tuple[Any, str | None]],
    ) -> Any:
        """GET ``url`` with throttling and retries. ``decode`` returns (value, None), or
        (None, reason) for a body that asks to be retried; it raises FetchError to give up."""
        host = urlsplit(url).hostname or ""
        last_error = "no attempt made"
        status: int | None = None
        for attempt in range(self.max_retries + 1):
            if attempt:
                log.info("Retrying %s in %.1fs (attempt %d): %s", host, wait, attempt + 1, last_error)
                self._sleep(wait)
            self._throttle(host)
            try:
                response = self._client.get(url, params=params, headers=headers)
            except httpx.ProxyError as exc:  # the local proxy refused: configuration, not a transient fault
                raise FetchError(f"Proxy refused {url}: {exc}", url=url) from exc
            except httpx.TransportError as exc:  # timeouts, DNS and connection errors
                last_error, status = f"{type(exc).__name__}: {exc}", None
                wait = self._backoff(attempt, None)
                continue

            status = response.status_code
            if status in RETRY_STATUSES:
                last_error = f"HTTP {status}"
                wait = self._backoff(attempt, parse_retry_after(response.headers.get("Retry-After")))
                continue
            if status >= 400:
                raise FetchError(f"HTTP {status} from {response.url}", url=str(response.url), status=status)

            value, retry_reason = decode(response)
            if retry_reason is not None:
                last_error = retry_reason
                wait = self._backoff(attempt, parse_retry_after(response.headers.get("Retry-After")))
                continue
            return value

        raise FetchError(f"Giving up on {url} after {self.max_retries + 1} attempts: {last_error}", url=url, status=status)


def _decode_json(response: httpx.Response) -> tuple[Any, str | None]:
    try:
        body = json.loads(response.content.decode("utf-8-sig"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise FetchError(f"Invalid JSON from {response.url}: {exc}", url=str(response.url),
                         status=response.status_code) from exc
    error = body.get("error") if isinstance(body, dict) else None
    if isinstance(error, dict):
        code = str(error.get("code", ""))
        if code in RETRY_API_ERRORS:
            return None, f"API error {code}"
        raise FetchError(f"API error {code}: {error.get('info', '')}", url=str(response.url),
                         status=response.status_code)
    return body, None
