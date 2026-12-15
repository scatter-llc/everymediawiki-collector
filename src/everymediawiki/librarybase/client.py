"""The Librarybase API: read entities, log in with a bot password, write edits.

Polite by the plan's rules: edits at least ``edit_interval`` seconds apart,
``maxlag`` on every request, and exponential backoff when throttled, lagged
or when a save fails for a passing reason.
"""

from __future__ import annotations

import json
import logging
import random
import time
from collections.abc import Callable, Iterable, Iterator, Mapping
from datetime import datetime
from typing import Any

import httpx

from ..http import RETRY_STATUSES, parse_retry_after

log = logging.getLogger(__name__)

DEFAULT_API = "https://librarybase.org/w/api.php"
RETRY_ERRORS = frozenset({"maxlag", "ratelimited", "failed-save", "readonly"})
BATCH = 50
ENTITY_BATCH = 10
SEARCH_CAP = 10_000
"""CirrusSearch pages no further than this."""


class LibrarybaseError(RuntimeError):
    def __init__(self, message: str, code: str | None = None):
        super().__init__(message)
        self.code = code


class EditConflict(LibrarybaseError):
    """The item changed since it was read."""


class LibrarybaseClient:
    def __init__(
        self,
        user_agent: str,
        api_url: str = DEFAULT_API,
        *,
        edit_interval: float = 1.0,
        read_interval: float = 0.2,
        maxlag: int = 5,
        timeout: float = 60.0,
        max_retries: int = 6,
        max_backoff: float = 300.0,
        transport: httpx.BaseTransport | None = None,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
    ):
        self.api_url = api_url
        self.edit_interval = edit_interval
        self.read_interval = read_interval
        self.maxlag = maxlag
        self.max_retries = max_retries
        self.max_backoff = max_backoff
        self._sleep = sleep
        self._clock = clock
        self._last_read = self._last_edit = None
        self._csrf: str | None = None
        self.user: str | None = None
        self._client = httpx.Client(
            headers={"User-Agent": user_agent, "Accept-Encoding": "gzip"},
            timeout=timeout, follow_redirects=True, transport=transport,
        )

    def close(self) -> None:
        self._client.close()

    def __enter__(self) -> LibrarybaseClient:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    # --- transport ---

    def _pace(self, last: float | None, interval: float) -> None:
        if last is not None:
            wait = interval - (self._clock() - last)
            if wait > 0:
                self._sleep(wait)

    def _request(self, method: str, params: Mapping[str, Any], *, edit: bool = False) -> dict:
        params = {**params, "format": "json", "formatversion": "2", "maxlag": str(self.maxlag)}
        last = "no attempt made"
        for attempt in range(self.max_retries + 1):
            if attempt:
                delay = min(self.max_backoff, 2.0 * 2 ** (attempt - 1) * random.uniform(0.8, 1.2))
                delay = max(delay, retry_after or 0.0)
                log.info("Librarybase: retrying in %.0fs (%s)", delay, last)
                self._sleep(delay)
            if edit:
                self._pace(self._last_edit, self.edit_interval)
                self._last_edit = self._clock()
            else:
                self._pace(self._last_read, self.read_interval)
                self._last_read = self._clock()
            retry_after = None
            try:
                if method == "GET":
                    r = self._client.get(self.api_url, params=params)
                else:
                    r = self._client.post(self.api_url, data=params)
            except httpx.TransportError as exc:
                if "new" in params:
                    # The item may have been created: retrying could make a second one.
                    raise LibrarybaseError(f"Creating an item failed uncertainly: {exc}", "uncertain") from exc
                last = f"{type(exc).__name__}: {exc}"
                continue
            retry_after = parse_retry_after(r.headers.get("Retry-After"))
            if r.status_code in RETRY_STATUSES:
                if "new" in params and r.status_code not in (429, 503):
                    raise LibrarybaseError(f"Creating an item failed uncertainly: HTTP {r.status_code}", "uncertain")
                last = f"HTTP {r.status_code}"
                continue
            if r.status_code >= 400:
                raise LibrarybaseError(f"HTTP {r.status_code} from Librarybase")
            try:
                body = r.json()
            except ValueError:
                if "Allowed memory size" in r.text[:500]:
                    raise LibrarybaseError("Librarybase ran out of memory answering", "toolarge") from None
                # An HTML error page from a proxy, or a cut-off answer: passing.
                last = f"not JSON (HTTP {r.status_code}): {r.text[:120]!r}"
                if "new" in params:
                    raise LibrarybaseError(f"Creating an item failed uncertainly: {last}", "uncertain") from None
                continue
            error = body.get("error") if isinstance(body, dict) else None
            if error:
                code = error.get("code", "")
                if code in RETRY_ERRORS:
                    last = f"API error {code}"
                    continue
                if code == "editconflict":
                    raise EditConflict(error.get("info", code), code)
                if code == "badtoken":
                    self._csrf = None
                raise LibrarybaseError(f"API error {code}: {error.get('info', '')}", code)
            return body
        raise LibrarybaseError(f"Giving up after {self.max_retries + 1} attempts: {last}")

    def get(self, **params: Any) -> dict:
        return self._request("GET", params)

    # --- reading ---

    def entities(self, qids: Iterable[str]) -> Iterator[tuple[str, dict | None]]:
        """(qid, entity JSON), or (qid, None) for one that doesn't exist.

        Wiki items with a hundred extension statements are large: they are read
        ENTITY_BATCH at a time, and a batch the server runs out of memory on is halved."""
        qids = list(dict.fromkeys(qids))
        for i in range(0, len(qids), ENTITY_BATCH):
            yield from self._entities(qids[i:i + ENTITY_BATCH])

    def _entities(self, batch: list[str]) -> Iterator[tuple[str, dict | None]]:
        try:
            found = self.get(action="wbgetentities", ids="|".join(batch),
                             props="info|labels|descriptions|claims", languages="en")["entities"]
        except LibrarybaseError as exc:
            if exc.code != "toolarge" or len(batch) == 1:
                raise
            half = len(batch) // 2
            yield from self._entities(batch[:half])
            yield from self._entities(batch[half:])
            return
        for q in batch:
            e = found.get(q)
            yield q, None if e is None or "missing" in e else e

    def search(self, query: str, namespace: int = 120) -> list[str]:
        """Item ids matching a CirrusSearch query such as ``haswbstatement:P19=Q414``.
        The search index trails edits by a few minutes."""
        out: list[str] = []
        offset: int | None = 0
        while offset is not None:
            body = self.get(action="query", list="search", srsearch=query, srnamespace=namespace,
                            srlimit=500, sroffset=offset, srprop="")
            out += [h["title"].rsplit(":", 1)[-1] for h in body["query"]["search"]]
            offset = body.get("continue", {}).get("sroffset")
        if len(out) >= SEARCH_CAP:
            log.warning("Search %r stopped at %d results (the search's limit): some items were missed",
                        query, len(out))
        return out

    def creations_since(self, since: datetime, namespace: int = 120) -> list[str]:
        """Items this account created at or after ``since`` (UTC), newest first."""
        if self.user is None:
            raise LibrarybaseError("Not logged in")
        body = self.get(action="query", list="usercontribs", ucuser=self.user, ucnamespace=namespace,
                        ucshow="new", ucend=since.strftime("%Y-%m-%dT%H:%M:%SZ"), uclimit=50, ucprop="title")
        return [c["title"].rsplit(":", 1)[-1] for c in body["query"]["usercontribs"]]

    def properties_labelled(self, label: str, language: str = "en") -> list[tuple[str, str | None]]:
        """(property id, datatype) of every property whose ``language`` label is exactly ``label``
        (ignoring case and edge whitespace)."""
        want = label.strip().casefold()
        body = self.get(action="wbsearchentities", type="property", search=label, language=language,
                        strictlanguage="1", limit=50)
        return [(h["id"], h.get("datatype")) for h in body.get("search", [])
                if str(h.get("label", "")).strip().casefold() == want]

    def wait(self, seconds: float) -> None:
        self._sleep(seconds)

    def monolingual_languages(self) -> set[str]:
        body = self.get(action="query", meta="wbcontentlanguages", wbclcontext="monolingualtext")
        langs = body["query"]["wbcontentlanguages"]
        return set(langs) if isinstance(langs, dict) else {x["code"] for x in langs}

    # --- writing ---

    def login(self, user: str, password: str) -> str:
        token = self.get(action="query", meta="tokens", type="login")["query"]["tokens"]["logintoken"]
        result = self._request("POST", {"action": "login", "lgname": user, "lgpassword": password,
                                        "lgtoken": token})["login"]
        if result.get("result") != "Success":
            raise LibrarybaseError(f"Login failed: {result.get('reason') or result.get('result')}")
        self.user = result["lgusername"]
        self._csrf = None
        return self.user

    def _token(self) -> str:
        if self._csrf is None:
            self._csrf = self.get(action="query", meta="tokens")["query"]["tokens"]["csrftoken"]
        return self._csrf

    def edit_entity(self, qid: str | None, data: dict, *, base_revision: int | None,
                    summary: str, new: str = "item") -> tuple[str, int, dict | None]:
        """Create an entity of type ``new`` (``qid`` None) or edit one; returns (id, new revision,
        the entity's statements after the edit by property, or None if the answer left them out)."""
        e = self.edit_entity_json(qid, data, base_revision=base_revision, summary=summary, new=new)
        claims = e.get("claims")
        return e["id"], int(e["lastrevid"]), claims if isinstance(claims, dict) else None

    def edit_entity_json(self, qid: str | None, data: dict, *, base_revision: int | None, summary: str,
                         new: str = "item") -> dict:
        """Like :meth:`edit_entity`, but returns the saved entity as Librarybase gives it."""
        if self.user is None:
            raise LibrarybaseError("Not logged in")
        params: dict[str, Any] = {"action": "wbeditentity", "data": json.dumps(data, ensure_ascii=False),
                                  "summary": summary, "bot": "1", "assert": "user", "token": self._token()}
        if qid is None:
            params["new"] = new
        else:
            params["id"] = qid
            if base_revision is not None:
                params["baserevid"] = str(base_revision)
        return self._request("POST", params, edit=True)["entity"]
