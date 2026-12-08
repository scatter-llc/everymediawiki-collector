"""Wikimedia: the site matrix on Meta-Wiki.

Language editions are named "[Language] [Project]" in English ("English
Wikipedia", "Sicilian Wiktionary"); special wikis (Commons, Meta-Wiki, chapter
wikis) keep the site matrix's name, except where that is just "Wikipedia" or
"Wikimedia" (Wikidata, test wikis, Wikimania, some chapters). These names take precedence over a wiki's
own ``sitename``, which is just "Wikipedia" for every Wikipedia.

Every wiki is stored, including closed, private and fishbowl ones; those flags
become the listing's status, and whether to check such wikis is decided later.
"""

from __future__ import annotations

import re
from collections.abc import Iterator
from typing import Any
from urllib.parse import urlsplit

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


# The site matrix names many special wikis just "Wikipedia" or "Wikimedia".
GENERIC_NAMES = {"Wikipedia", "Wikimedia"}
SPECIAL_NAMES = {
    "wikidata": "Wikidata",
    "testwikidata": "Test Wikidata",
    "test": "Test Wikipedia",
    "test2": "Test2 Wikipedia",
    "labs": "Wikitech",
    "nostalgia": "Nostalgia Wikipedia",
    "wikimania": "Wikimania",
    "nlwikimedia": "Wikimedia Nederland",
    "nzwikimedia": "Wikimedia New Zealand",
    "plwikimedia": "Wikimedia Polska",
    "romdwikimedia": "Wikimedia Romania and Moldova",
    "sewikimedia": "Wikimedia Sverige",
    "thwikimedia": "Wikimedia Thailand",
    "vewikimedia": "Wikimedia Venezuela",
}


def special_name(code: str | None, sitename: str | None, url: str | None,
                 languages: dict[str, str] | None = None) -> str | None:
    """A distinct English name for a special wiki. ``languages``: code -> English name.

    >>> special_name("arbcom-fi", "Arbitration Committee", None, {"fi": "Finnish"})
    'Finnish Wikipedia Arbitration Committee'

    >>> special_name("wikimania2012", "Wikipedia", "https://wikimania2012.wikimedia.org")
    'Wikimania 2012'
    >>> special_name("commons", "Wikimedia Commons", "https://commons.wikimedia.org")
    'Wikimedia Commons'
    >>> special_name("newthing", "Wikimedia", "https://newthing.wikimedia.org")
    'Wikimedia (newthing.wikimedia.org)'
    """
    code = code or ""
    if code in SPECIAL_NAMES:
        return SPECIAL_NAMES[code]
    if (m := re.fullmatch(r"arbcom-([a-z-]+)", code)) and m[1] in (languages or {}):
        return f"{languages[m[1]]} Wikipedia Arbitration Committee"
    if m := re.fullmatch(r"wikimania(\d{4})", code):
        return f"Wikimania {m[1]}"
    if sitename in GENERIC_NAMES and url:
        return f"{sitename} ({urlsplit(url).hostname})"
    return sitename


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

    def _listing(self, site: dict[str, Any], lang: dict[str, Any] | None,
                 languages: dict[str, str] | None = None) -> Listing:
        if lang is not None:
            name = edition_name(lang.get("localname"), site.get("code"), site.get("sitename"))
            raw = {**site, "lang": lang.get("code"), "localname": lang.get("localname")}
        else:
            name = special_name(site.get("code"), site.get("sitename"), site.get("url"), languages)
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
        languages = {v["code"]: v["localname"] for k, v in matrix.items()
                     if k not in ("count", "specials") and v.get("code") and v.get("localname")}
        for key, value in matrix.items():
            if key == "count":
                continue
            if key == "specials":
                for site in value:
                    yield self._listing(site, None, languages)
            else:
                for site in value.get("site", []):
                    yield self._listing(site, value)
