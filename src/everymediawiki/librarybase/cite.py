"""Where a statement came from: the item and URL of the exact record it was read in.

Every reference names the record: a source's listing (its wiki or website as
"stated in", the record's URL as reference URL), or, for what a check learned,
the wiki's own ``meta=siteinfo`` URL with no item.
"""

from __future__ import annotations

from collections.abc import Mapping
from urllib.parse import quote, urlencode

from . import ids

WIKIAPIARY_PAGE = "https://wikiapiary.com/w/index.php?curid={}"
MIRAHEZE_RECORD = ("https://meta.miraheze.org/w/api.php?action=query&list=wikidiscover&wdstate=all"
                   "&wdprop=url|sitename|languagecode|category|creationdate|closuredate|inactivedate|deletiondate"
                   "&wdwikis={}&format=json&formatversion=2")
WIKIMEDIA_RECORD = "https://meta.wikimedia.org/w/api.php?action=sitematrix&smlimit=5000&format=json&formatversion=2"
"""The site matrix has no filter for one wiki: the whole list is the record."""
WIKIBASE_CLOUD_RECORD = "https://www.wikibase.cloud/api/wiki/{}"
WIKIGG_DIRECTORY = "https://www.wiki.gg/wikis"
WEIRDGLOOP_INTERWIKI = ("https://meta.weirdgloop.org/api.php?action=query&meta=siteinfo&siprop=interwikimap"
                        "&format=json&formatversion=2")
WEIRDGLOOP_HOMEPAGE = "https://weirdgloop.org/"
WIKIBASE_WORLD_ENTITY = "https://wikibase.world/entity/{}"
WIKIDATA_ENTITY = "http://www.wikidata.org/entity/{}"


def listing(source: str, source_id: str, raw: Mapping | None) -> tuple[str, str] | None:
    """("stated in" item, reference URL) for a source's listing of a wiki."""
    raw = raw or {}
    if source == "wikiapiary":
        return ids.WIKIAPIARY, WIKIAPIARY_PAGE.format(quote(source_id))
    if source == "miraheze":
        return ids.META_MIRAHEZE, MIRAHEZE_RECORD.format(quote(source_id))
    if source == "wikimedia":
        return ids.META_WIKIMEDIA, WIKIMEDIA_RECORD
    if source == "wikibase-cloud":
        return ids.WIKIBASE_CLOUD, WIKIBASE_CLOUD_RECORD.format(quote(source_id))
    if source == "wikigg":
        return ids.WIKI_GG, WIKIGG_DIRECTORY
    if source == "weirdgloop":
        if raw.get("interwiki_prefixes"):
            return ids.META_WEIRDGLOOP, WEIRDGLOOP_INTERWIKI
        return ids.WEIRD_GLOOP, WEIRDGLOOP_HOMEPAGE
    if source == "wikibase-world":
        return ids.WIKIBASE_WORLD_WIKI, WIKIBASE_WORLD_ENTITY.format(source_id)
    if source == "wikidata":
        return ids.WIKIDATA, WIKIDATA_ENTITY.format(source_id.split("#", 1)[0])
    return None


def siteinfo(api_url: str | None, siprop: str = "general") -> str | None:
    """The check's request for one part of a wiki's siteinfo.

    >>> siteinfo("https://x.org/w/api.php", "extensions")
    'https://x.org/w/api.php?action=query&meta=siteinfo&siprop=extensions'
    """
    if not api_url:
        return None
    joiner = "&" if "?" in api_url else "?"
    return api_url + joiner + urlencode({"action": "query", "meta": "siteinfo", "siprop": siprop})


SIPROP = {ids.USES_EXTENSION: "extensions", ids.USES_SKIN: "skins"}
"""The siteinfo part each property is read from; ``general`` for the rest."""
