"""Finding a wiki's API URL when no source gave one.

In order: API URLs the sources gave; the RSD ``EditURI`` link on the wiki's
home page (MediaWiki puts it in every page head); then the two common install
paths, ``<base>/w/api.php`` and ``<base>/api.php``. Each candidate is accepted
only if a ``siteinfo`` request to it succeeds.
"""

from __future__ import annotations

import re
from html.parser import HTMLParser
from urllib.parse import urljoin, urlsplit, urlunsplit


class _LinkFinder(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.edituri: str | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag != "link" or self.edituri:
            return
        a = {k.lower(): (v or "") for k, v in attrs}
        if a.get("rel", "").lower() == "edituri" and a.get("href"):
            self.edituri = a["href"]


def edituri_api_url(html: str, page_url: str) -> str | None:
    """The API URL named by a page's ``<link rel="EditURI">``, made absolute, query removed."""
    finder = _LinkFinder()
    try:
        finder.feed(html)
    except Exception:  # noqa: BLE001 - malformed HTML is just "no link"
        return None
    if not finder.edituri:
        return None
    url = urljoin(page_url, finder.edituri)
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.path.endswith("api.php"):
        return None
    return urlunsplit((parts.scheme, parts.netloc, parts.path, "", ""))


def base_url(domain: str, path: str, scheme: str = "https") -> str:
    return f"{scheme}://{domain}{path}"


def guessed_api_urls(base: str) -> list[str]:
    base = base.rstrip("/")
    return [f"{base}/w/api.php", f"{base}/api.php"]


def scheme_of(url: str | None) -> str:
    if url and re.match(r"^http://", url, re.I):
        return "http"
    return "https"
