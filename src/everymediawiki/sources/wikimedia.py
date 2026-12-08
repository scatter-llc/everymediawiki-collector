"""Wikimedia: the site matrix on Meta-Wiki.

Language editions are named "[Language] [Project]" in English ("English
Wikipedia", "Sicilian Wiktionary"); special wikis (Commons, Meta-Wiki, chapter
wikis) keep the site matrix's name. These names take precedence over a wiki's
own ``sitename``, which is just "Wikipedia" for every Wikipedia.

Every wiki is stored, including closed, private and fishbowl ones; those flags
become the listing's status, and whether to check such wikis is decided later.
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

from .base import Cursor, Listing, Page, Source, mediawiki_pages
from ..http import PoliteClient

FLAGS = ("closed", "private", "fishbowl", "nonglobal")

# Site-matrix project codes -> English project names. The matrix's own
# "sitename" is in the wiki's language ("Wikipédia", "Wikizziunariu").
PROJECTS = {
    "wiki": "Wikipedia",
    "wiktionary": "Wiktionary",
    "wikibooks": "Wikibooks",
    "wikiquote": "Wikiquote",
    "wikisource": "Wikisource",
    "wikinews": "Wikinews",
    "wikiversity": "Wikiversity",
    "wikivoyage": "Wikivoyage",
}


def edition_name(language: str | None, code: str | None, sitename: str | None) -> str | None:
    """"[Language] [Project]" for a language edition, e.g. "Sicilian Wiktionary"."""
    project = PROJECTS.get(code or "")
    if language and project:
        return f"{language} {project}"
    if language and sitename:
        return f"{language} {sitename}"
    return sitename


class Wikimedia(Source):
    name = "wikimedia"
    description = "Wikimedia projects (Meta-Wiki action=sitematrix)"
    endpoint = "https://meta.wikimedia.org/w/api.php"

    def fetch(self, client: PoliteClient, cursor: Cursor | None = None) -> Iterator[Page]:
        params = {"action": "sitematrix", "smlimit": "5000"}
        yield from mediawiki_pages(client, self.endpoint, params, cursor)

    def _listing(self, site: dict[str, Any], lang: dict[str, Any] | None) -> Listing:
        if lang is not None:
            name = edition_name(lang.get("localname"), site.get("code"), site.get("sitename"))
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
