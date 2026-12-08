"""WikiApiary: the seed source.

Reads every page in ``Category:Website`` with its wikitext and parses the
``{{Website}}`` template. ``action=ask`` is avoided on purpose: it returns 429s
and ignores large offsets. The site sits behind a web application firewall, so
requests are spaced by the client's ``min_interval`` (1 s by default).
"""

from __future__ import annotations

import logging
from collections.abc import Iterator
from typing import Any

import mwparserfromhell

from .base import Cursor, Listing, Page, Source, is_yes, mediawiki_pages
from ..http import PoliteClient

log = logging.getLogger(__name__)

# Yes/No fields of {{Website}} that become status flags when "Yes".
FLAG_FIELDS = ("Active", "Defunct", "Audited", "Validated", "Curated", "Demote", "Error")


def _template_params(wikitext: str) -> dict[str, str] | None:
    code = mwparserfromhell.parse(wikitext)
    for template in code.filter_templates(recursive=False):
        name = str(template.name).strip().replace("_", " ")
        if name[:1].upper() + name[1:] == "Website":
            return {
                str(p.name).strip(): str(p.value).strip()
                for p in template.params
                if p.showkey
            }
    return None


def _content(page: dict[str, Any]) -> str | None:
    revisions = page.get("revisions") or []
    if not revisions:
        return None
    rev = revisions[0]
    slot = (rev.get("slots") or {}).get("main", rev)
    return slot.get("content", slot.get("*"))


class WikiApiary(Source):
    name = "wikiapiary"
    description = "WikiApiary Category:Website pages ({{Website}} template)"
    endpoint = "https://wikiapiary.com/w/api.php"

    def fetch(self, client: PoliteClient, cursor: Cursor | None = None) -> Iterator[Page]:
        params = {
            "action": "query",
            "generator": "categorymembers",
            "gcmtitle": "Category:Website",
            "gcmnamespace": "0",
            "gcmlimit": "50",
            "prop": "revisions",
            "rvprop": "content",
            "rvslots": "main",
        }
        yield from mediawiki_pages(client, self.endpoint, params, cursor)

    def parse(self, body: Any) -> Iterator[Listing]:
        pages = (body.get("query") or {}).get("pages") or []
        if isinstance(pages, dict):  # formatversion=1
            pages = list(pages.values())
        for page in pages:
            text = _content(page)
            if text is None:  # content arrives in a later batch (rvcontinue)
                continue
            params = _template_params(text)
            if params is None:
                log.debug("No {{Website}} template on %s", page.get("title"))
                continue
            yield Listing(
                source=self.name,
                source_id=str(page["pageid"]),
                site_name=params.get("Name") or page.get("title"),
                site_url=params.get("URL") or None,
                api_url=params.get("API URL") or None,
                status=tuple(f.lower() for f in FLAG_FIELDS if is_yes(params.get(f, ""))),
                raw={"title": page.get("title"), "template": params},
            )
