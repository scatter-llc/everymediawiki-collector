"""Wikimedia: the site matrix on Meta-Wiki.

Every wiki is stored, including closed, private and fishbowl ones; those flags
become the listing's status, and whether to check such wikis is decided later.
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

from .base import Cursor, Listing, Page, Source, mediawiki_pages
from ..http import PoliteClient

FLAGS = ("closed", "private", "fishbowl", "nonglobal")


class Wikimedia(Source):
    name = "wikimedia"
    description = "Wikimedia projects (Meta-Wiki action=sitematrix)"
    endpoint = "https://meta.wikimedia.org/w/api.php"

    def fetch(self, client: PoliteClient, cursor: Cursor | None = None) -> Iterator[Page]:
        params = {"action": "sitematrix", "smlimit": "5000"}
        yield from mediawiki_pages(client, self.endpoint, params, cursor)

    def _listing(self, site: dict[str, Any], lang: dict[str, Any] | None) -> Listing:
        if lang is not None:
            name = f"{site.get('sitename')} ({lang.get('code')})"
            raw = {**site, "lang": lang.get("code"), "localname": lang.get("localname")}
        else:
            name = site.get("sitename")
            raw = dict(site)
        return Listing(
            source=self.name,
            source_id=site["dbname"],
            site_name=name,
            site_url=site.get("url"),
            status=tuple(f for f in FLAGS if site.get(f) not in (None, False)),
            raw=raw,
        )

    def parse(self, body: Any) -> Iterator[Listing]:
        matrix = body.get("sitematrix") or {}
        for key, value in matrix.items():
            if key == "count":
                continue
            if key == "specials":
                for site in value:
                    yield self._listing(site, None)
            else:
                for site in value.get("site", []):
                    yield self._listing(site, value)
