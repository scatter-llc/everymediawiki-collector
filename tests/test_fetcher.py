"""The polite async fetcher: per-host and per-IP limits, DNS, back-off, size cap."""

import asyncio
import time
from collections import defaultdict

import httpx
import pytest

from everymediawiki.fetcher import FetchFailure, KeyLimiter, WikiFetcher

DNS = {"a.example": ["192.0.2.1"], "b.example": ["192.0.2.2"], "farm1.example": ["192.0.2.9"],
       "farm2.example": ["192.0.2.9"]}


async def resolver(host):
    if host not in DNS:
        raise OSError(f"no such host {host}")
    return DNS[host]


class Server:
    """Async mock transport that records concurrency per host."""

    def __init__(self, handler=None, delay=0.02):
        self.handler = handler or (lambda r: httpx.Response(200, json={"ok": True}))
        self.delay = delay
        self.inflight = defaultdict(int)
        self.max_inflight = defaultdict(int)
        self.total_inflight = 0
        self.max_total = 0
        self.starts = defaultdict(list)
        self.requests = []

    async def __call__(self, request):
        host = request.url.host
        self.requests.append(request)
        self.starts[host].append(time.monotonic())
        self.inflight[host] += 1
        self.total_inflight += 1
        self.max_inflight[host] = max(self.max_inflight[host], self.inflight[host])
        self.max_total = max(self.max_total, self.total_inflight)
        try:
            await asyncio.sleep(self.delay)
            return self.handler(request)
        finally:
            self.inflight[host] -= 1
            self.total_inflight -= 1


def fetcher(server, **kw):
    kw.setdefault("interval", 0.0)
    kw.setdefault("resolver", resolver)
    return WikiFetcher("TestBot/1 (+https://example.test)", transport=httpx.MockTransport(server), **kw)


def run(coro):
    return asyncio.run(coro)


def test_one_request_at_a_time_per_host_but_hosts_in_parallel():
    server = Server()

    async def go():
        f = fetcher(server)
        urls = [f"https://{h}/w/api.php?n={i}" for i in range(5) for h in ("a.example", "b.example")]
        await asyncio.gather(*(f.get(u) for u in urls))
        await f.aclose()

    run(go())
    assert server.max_inflight == {"a.example": 1, "b.example": 1}
    assert server.max_total == 2


def test_hosts_sharing_an_ip_are_limited_together():
    server = Server()

    async def go():
        f = fetcher(server)
        await asyncio.gather(*(f.get(f"https://farm{1 + i % 2}.example/api.php?n={i}") for i in range(6)))
        await f.aclose()

    run(go())
    assert server.max_total == 1  # farm1 and farm2 resolve to the same IP


def test_without_dns_precheck_only_hosts_are_limited():
    server = Server()

    async def go():
        f = fetcher(server, dns_precheck=False)
        await asyncio.gather(*(f.get(f"https://farm{1 + i % 2}.example/api.php?n={i}") for i in range(6)))
        await f.aclose()

    run(go())
    assert server.max_total == 2


def test_interval_between_requests_to_one_host():
    server = Server(delay=0)

    async def go():
        f = fetcher(server, interval=0.05)
        await asyncio.gather(*(f.get(f"https://a.example/api.php?n={i}") for i in range(3)))
        await f.aclose()

    run(go())
    starts = server.starts["a.example"]
    gaps = [b - a for a, b in zip(starts, starts[1:])]
    assert all(g >= 0.045 for g in gaps), gaps


def test_global_concurrency_cap():
    server = Server()
    hosts = [f"h{i}.example" for i in range(8)]
    for h in hosts:
        DNS[h] = [f"198.51.100.{hosts.index(h)}"]

    async def go():
        f = fetcher(server, concurrency=3)
        await asyncio.gather(*(f.get(f"https://{h}/api.php") for h in hosts))
        await f.aclose()

    run(go())
    assert server.max_total == 3


def test_unresolvable_host_fails_without_a_request():
    server = Server()

    async def go():
        f = fetcher(server)
        with pytest.raises(FetchFailure) as err:
            await f.get("https://nowhere.example/api.php")
        with pytest.raises(FetchFailure):  # cached
            await f.get("https://nowhere.example/w/api.php")
        await f.aclose()
        return err.value

    assert run(go()).kind == "dns"
    assert server.requests == []


def test_429_waits_for_retry_after_then_succeeds():
    answers = [httpx.Response(429, headers={"Retry-After": "0"}), httpx.Response(200, json={"n": 2})]
    server = Server(lambda r: answers.pop(0), delay=0)

    async def go():
        f = fetcher(server)
        resp = await f.get("https://a.example/api.php")
        await f.aclose()
        return resp.json()

    assert run(go()) == {"n": 2}
    assert len(server.requests) == 2


def test_persistent_503_becomes_an_http_failure():
    server = Server(lambda r: httpx.Response(503, headers={"Retry-After": "0"}), delay=0)

    async def go():
        f = fetcher(server, max_retries=2)
        with pytest.raises(FetchFailure) as err:
            await f.get("https://a.example/api.php")
        await f.aclose()
        return err.value

    err = run(go())
    assert (err.kind, err.status) == ("http", 503)
    assert len(server.requests) == 3


def test_other_errors_are_not_retried():
    server = Server(lambda r: httpx.Response(404), delay=0)

    async def go():
        f = fetcher(server)
        with pytest.raises(FetchFailure, match="HTTP 404"):
            await f.get("https://a.example/api.php")
        await f.aclose()

    run(go())
    assert len(server.requests) == 1


@pytest.mark.parametrize(
    ("exc", "kind"),
    [(httpx.ReadTimeout("slow"), "timeout"), (httpx.ConnectError("refused"), "connect"),
     (httpx.ConnectError("[SSL: CERTIFICATE_VERIFY_FAILED]"), "tls"), (httpx.ProxyError("403"), "proxy")],
)
def test_transport_errors_are_classified(exc, kind):
    def handler(request):
        raise exc

    async def go():
        f = WikiFetcher("TestBot/1", interval=0, resolver=resolver, transport=httpx.MockTransport(handler))
        with pytest.raises(FetchFailure) as err:
            await f.get("https://a.example/api.php")
        await f.aclose()
        return err.value

    assert run(go()).kind == kind


def test_response_size_cap():
    server = Server(lambda r: httpx.Response(200, content=b"x" * 5000), delay=0)

    async def go():
        f = fetcher(server, max_bytes=1000)
        with pytest.raises(FetchFailure) as err:
            await f.get("https://a.example/api.php")
        await f.aclose()
        return err.value

    assert run(go()).kind == "too_large"


def test_user_agent_and_bom():
    server = Server(lambda r: httpx.Response(200, content='﻿{"a": 1}'.encode()), delay=0)

    async def go():
        f = fetcher(server)
        resp = await f.get("https://a.example/api.php", {"action": "query"})
        await f.aclose()
        return resp

    resp = run(go())
    assert resp.json() == {"a": 1}
    assert server.requests[0].headers["User-Agent"] == "TestBot/1 (+https://example.test)"
    assert server.requests[0].url.params["action"] == "query"
    assert server.requests[0].method == "GET"


def test_limiter_cool_down():
    now = [0.0]
    limiter = KeyLimiter(1.0, clock=lambda: now[0])
    limiter.cool_down(["host:a"], 30)
    assert limiter._next["host:a"] == 30
