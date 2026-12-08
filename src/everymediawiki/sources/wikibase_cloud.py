"""wikibase.cloud: the platform's public wiki list.

Response shape, from wbstack/api's PublicWikiController and PublicWikiResource:
a Laravel paginator, ``{"data": [...], "meta": {"current_page", "last_page"}}``,
each wiki carrying ``id``, ``domain``, ``domain_decoded``, ``sitename``,
``description``, ``wiki_site_stats`` and ``logo_url``. At most 100 per page.
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

from .base import Cursor, Listing, Page, Source
from ..http import PoliteClient


class WikibaseCloud(Source):
    name = "wikibase-cloud"
    description = "wikibase.cloud hosted Wikibases (public wiki API)"
    endpoint = "https://www.wikibase.cloud/api/wiki"

    def fetch(self, client: PoliteClient, cursor: Cursor | None = None) -> Iterator[Page]:
        page = int((cursor or {}).get("page", 1))
        while True:
            body = client.get_json(
                self.endpoint,
                params={"page": page, "per_page": 100, "sort": "sitename", "direction": "asc"},
            )
            meta = body.get("meta") or {}
            current = int(meta.get("current_page", page))
            last = int(meta.get("last_page", current))
            more = bool(body.get("data")) and current < last
            yield Page(body=body, next_cursor={"page": current + 1} if more else None)
            if not more:
                return
            page = current + 1

    def parse(self, body: Any) -> Iterator[Listing]:
        for wiki in body.get("data") or []:
            domain = wiki.get("domain")
            yield Listing(
                source=self.name,
                source_id=str(wiki.get("id", domain)),
                site_name=wiki.get("sitename"),
                site_url=f"https://{domain}" if domain else None,
                raw=dict(wiki),
            )
