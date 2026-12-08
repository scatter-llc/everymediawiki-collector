"""Miraheze: ``list=wikidiscover`` on Meta.

Response shape, from the WikiDiscover extension's ApiQueryWikiDiscover: wikis
are keyed by database name under ``query.wikidiscover.wikis``; state flags are
keys set to ``true`` (``public``/``private`` always, then one of ``deleted``,
``closed``, ``inactive`` -- which may be ``"exempt"`` -- or ``active``, plus
``locked``). ``url`` is the custom domain when one is set. Paging is by offset,
returned in ``continue.wdoffset``.
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

from .base import Cursor, Listing, Page, Source, mediawiki_pages
from ..http import PoliteClient

FLAGS = ("active", "inactive", "closed", "deleted", "private", "public", "locked")


class Miraheze(Source):
    name = "miraheze"
    description = "Miraheze wiki farm (list=wikidiscover)"
    endpoint = "https://meta.miraheze.org/w/api.php"

    def fetch(self, client: PoliteClient, cursor: Cursor | None = None) -> Iterator[Page]:
        params = {
            "action": "query",
            "list": "wikidiscover",
            "wdstate": "all",
            "wdprop": "url|sitename|languagecode|category|creationdate|closuredate|inactivedate|deletiondate",
            "wdlimit": "500",
        }
        yield from mediawiki_pages(client, self.endpoint, params, cursor)

    def parse(self, body: Any) -> Iterator[Listing]:
        wikis = ((body.get("query") or {}).get("wikidiscover") or {}).get("wikis") or {}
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
