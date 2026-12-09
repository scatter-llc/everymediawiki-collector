from datetime import UTC, datetime

import httpx
import pytest

from everymediawiki.http import FetchError, PoliteClient, parse_retry_after


class FakeTime:
    def __init__(self):
        self.now = 1000.0
        self.sleeps: list[float] = []

    def clock(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


def make_client(handler, t: FakeTime, **kw) -> PoliteClient:
    kw.setdefault("min_interval", 1.0)
    return PoliteClient("TestBot/1 (+https://example.test)", transport=httpx.MockTransport(handler),
                        sleep=t.sleep, clock=t.clock, **kw)


def test_sends_user_agent_and_decodes_bom():
    seen = {}

    def handler(request):
        seen["ua"] = request.headers["User-Agent"]
        return httpx.Response(200, content='﻿{"ok": "ü"}'.encode())

    t = FakeTime()
    assert make_client(handler, t).get_json("https://a.example/api") == {"ok": "ü"}
    assert seen["ua"] == "TestBot/1 (+https://example.test)"


def test_throttles_per_host():
    t = FakeTime()
    client = make_client(lambda r: httpx.Response(200, json={}), t, min_interval=1.0)
    client.get_json("https://a.example/1")
    client.get_json("https://b.example/1")  # other host: no wait
    assert t.sleeps == []
    t.now += 0.25
    client.get_json("https://a.example/2")
    assert t.sleeps == [pytest.approx(0.75)]


def test_honours_retry_after_on_429():
    responses = [httpx.Response(429, headers={"Retry-After": "7"}), httpx.Response(200, json={"n": 1})]
    t = FakeTime()
    client = make_client(lambda r: responses.pop(0), t)
    assert client.get_json("https://a.example/api") == {"n": 1}
    assert 7 in t.sleeps


def test_short_retry_after_still_backs_off():
    # WikiApiary answers bursts of 429 with a short Retry-After; retrying every second just burns the retries.
    t = FakeTime()
    client = make_client(lambda r: httpx.Response(429, headers={"Retry-After": "1"}), t,
                         max_retries=4, backoff_base=2.0, min_interval=1.0)
    with pytest.raises(FetchError):
        client.get_json("https://a.example/api")
    waits = [s for s in t.sleeps if s > 1.0]
    assert [round(s / b, 1) for s, b in zip(waits, (2, 4, 8, 16))] == [pytest.approx(1, abs=0.21)] * 4


def test_backs_off_exponentially_on_5xx_then_gives_up():
    calls = []

    def handler(request):
        calls.append(1)
        return httpx.Response(503)

    t = FakeTime()
    client = make_client(handler, t, max_retries=3, backoff_base=2.0, min_interval=0.0)
    with pytest.raises(FetchError, match="after 4 attempts: HTTP 503") as err:
        client.get_json("https://a.example/api")
    assert err.value.status == 503
    assert len(calls) == 4
    assert [round(s / b, 1) for s, b in zip(t.sleeps, (2, 4, 8))] == [pytest.approx(1, abs=0.21)] * 3


def test_backoff_is_capped():
    t = FakeTime()
    client = make_client(lambda r: httpx.Response(502), t, max_retries=2, backoff_base=1000, max_backoff=60, min_interval=0)
    with pytest.raises(FetchError):
        client.get_json("https://a.example/api")
    assert max(t.sleeps) == 60


def test_retries_timeouts():
    responses = [httpx.ReadTimeout("slow"), httpx.Response(200, json={"ok": True})]

    def handler(request):
        r = responses.pop(0)
        if isinstance(r, Exception):
            raise r
        return r

    t = FakeTime()
    assert make_client(handler, t).get_json("https://a.example/api") == {"ok": True}


def test_proxy_refusal_fails_at_once():
    def handler(request):
        raise httpx.ProxyError("403 Forbidden")

    t = FakeTime()
    with pytest.raises(FetchError, match="Proxy refused"):
        make_client(handler, t).get_json("https://a.example/api")
    assert t.sleeps == []


def test_retries_mediawiki_ratelimited_but_not_other_api_errors():
    responses = [
        httpx.Response(200, json={"error": {"code": "ratelimited", "info": "slow down"}}),
        httpx.Response(200, json={"error": {"code": "badvalue", "info": "nope"}}),
    ]
    t = FakeTime()
    client = make_client(lambda r: responses.pop(0), t)
    with pytest.raises(FetchError, match="API error badvalue"):
        client.get_json("https://a.example/api")
    assert responses == []


def test_client_errors_and_bad_json_are_not_retried():
    t = FakeTime()
    with pytest.raises(FetchError, match="HTTP 404"):
        make_client(lambda r: httpx.Response(404), t).get_json("https://a.example/api")
    with pytest.raises(FetchError, match="Invalid JSON"):
        make_client(lambda r: httpx.Response(200, text="<html>"), t).get_json("https://a.example/api")


@pytest.mark.parametrize(
    ("value", "expected"),
    [(None, None), ("", None), ("12", 12.0), ("soon", None),
     ("Tue, 08 Dec 2026 00:01:00 GMT", 60.0), ("Mon, 07 Dec 2026 00:00:00 GMT", 0.0)],
)
def test_parse_retry_after(value, expected):
    assert parse_retry_after(value, now=datetime(2026, 12, 8, tzinfo=UTC)) == expected


def test_get_text_shares_pacing_and_retries():
    responses = [httpx.Response(503), httpx.Response(200, text="<html>ok</html>")]
    t = FakeTime()
    client = make_client(lambda r: responses.pop(0), t, min_interval=0.0)
    assert client.get_text("https://a.example/page") == "<html>ok</html>"
    assert len(t.sleeps) == 1

