"""Miraheze: ``list=wikidiscover`` on Meta.

Response shape, from the WikiDiscover extension's ApiQueryWikiDiscover: wikis
are keyed by database name under ``query.wikidiscover.wikis``; state flags are
keys set to ``true`` (``public``/``private`` always, then one of ``deleted``,
``closed``, ``inactive`` -- which may be ``"exempt"`` -- or ``active``, plus
``locked``). ``url`` is the custom domain when one is set.

Paging is by ``wdoffset``, but the API returns no ``continue`` block (checked
against meta.miraheze.org, 2026-12-08), and ``count`` is the size of the page,
not the total. So pages are requested at increasing offsets until one comes
back with fewer than ``wdlimit`` wikis.
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

from .base import Cursor, Listing, Page, Source
from ..http import PoliteClient

FLAGS = ("active", "inactive", "closed", "deleted", "private", "public", "locked")
LIMIT = 500


class Miraheze(Source):
    name = "miraheze"
    description = "Miraheze wiki farm (list=wikidiscover)"
    endpoint = "https://meta.miraheze.org/w/api.php"
    limit = LIMIT

    def fetch(self, client: PoliteClient, cursor: Cursor | None = None) -> Iterator[Page]:
        params = {
            "action": "query",
            "list": "wikidiscover",
            "wdstate": "all",
            "wdprop": "url|sitename|languagecode|category|creationdate|closuredate|inactivedate|deletiondate",
            "wdlimit": str(self.limit),
            "format": "json",
            "formatversion": "2",
        }
        offset = int((cursor or {}).get("wdoffset", 0))
        while True:
            request = {**params, **({"wdoffset": str(offset)} if offset else {})}
            body = client.get_json(self.endpoint, params=request)
            got = len(_wikis(body))
            offset += got
            more = got >= self.limit
            yield Page(body=body, next_cursor={"wdoffset": offset} if more else None)
            if not more:
                return

    def parse(self, body: Any) -> Iterator[Listing]:
        wikis = _wikis(body)
        records = wikis.items() if isinstance(wikis, dict) else ((w.get("dbname"), w) for w in wikis)
        for dbname, wiki in records:
            dbname = wiki.get("dbname", dbname)
            status = []
            for flag in FLAGS:
                if flag not in wiki or wiki[flag] is False:
                    continue
                # formatversion=1 renders true as ""; "exempt" marks an exempt inactive wiki
                status.append(f"{flag}-exempt" if wiki[flag] == "exempt" else flag)
            yield Listing(
                source=self.name,
                source_id=str(dbname),
                site_name=wiki.get("sitename"),
                site_url=wiki.get("url"),
                status=tuple(status),
                raw=dict(wiki),
            )


def _wikis(body: Any) -> dict[str, Any] | list[Any]:
    if not isinstance(body, dict):
        return {}
    return ((body.get("query") or {}).get("wikidiscover") or {}).get("wikis") or {}
