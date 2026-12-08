"""The interface every source reader implements.

A reader has two halves, kept apart so parsers can be tested on recorded
responses without any network access:

* :meth:`Source.fetch` walks the source's paging and yields raw response
  bodies, each with the cursor needed to fetch the *next* one;
* :meth:`Source.parse` turns one raw body into :class:`Listing` records.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Iterator
from dataclasses import dataclass, field
from typing import Any

from ..http import PoliteClient

Cursor = dict[str, Any]


@dataclass(frozen=True)
class Listing:
    """One entry in a source, as the source describes it."""

    source: str
    source_id: str
    site_name: str | None = None
    site_url: str | None = None
    api_url: str | None = None
    status: tuple[str, ...] = ()
    """The source's own flags, lowercase, e.g. ``("active", "public")``."""
    extra_urls: tuple[str, ...] = ()
    """Other addresses the source gives for the same wiki."""
    raw: dict[str, Any] = field(default_factory=dict)

    @property
    def location_url(self) -> str | None:
        """The URL used to locate the wiki. API URLs give the most reliable path prefix."""
        return self.api_url or self.site_url


@dataclass(frozen=True)
class Page:
    body: Any
    next_cursor: Cursor | None
    """Pass to :meth:`Source.fetch` to resume after this page; ``None`` on the last page."""


class Source(ABC):
    name: str
    description: str
    endpoint: str

    @abstractmethod
    def fetch(self, client: PoliteClient, cursor: Cursor | None = None) -> Iterator[Page]:
        """Yield raw pages, starting from ``cursor`` (``None`` for the beginning)."""

    @abstractmethod
    def parse(self, body: Any) -> Iterator[Listing]:
        """Yield the listings in one raw page."""


def mediawiki_pages(
    client: PoliteClient, endpoint: str, params: dict[str, Any], cursor: Cursor | None
) -> Iterator[Page]:
    """Follow MediaWiki API ``continue`` blocks."""
    request = {**params, "format": "json", "formatversion": "2", **(cursor or {})}
    while True:
        body = client.get_json(endpoint, params=request)
        cont = body.get("continue") if isinstance(body, dict) else None
        yield Page(body=body, next_cursor=dict(cont) if cont else None)
        if not cont:
            return
        request = {**params, "format": "json", "formatversion": "2", **cont}


def is_yes(value: Any) -> bool:
    return str(value).strip().lower() in {"yes", "true", "1", "y"}
