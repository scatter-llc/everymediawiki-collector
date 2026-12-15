"""Librarybase property and item IDs used by the export.

These are fixed for librarybase.org: they name entities created for
EveryMediaWiki (see Project:Analytics/EveryMediaWiki on Librarybase).
"""

from __future__ import annotations

from collections.abc import Mapping

# --- properties ---
EXACT_MATCH = "P1"
ITEM_TYPE = "P19"
STATED_IN_DATASET = "P22"
"""Cited by references written before 2026-12-14; see :data:`LEGACY_DATASETS`."""
INTERNET_ARCHIVE_ID = "P24"
DATABASE_CODE = "P34"
TITLE = "P35"
HOST = "P37"
OFFICIAL_WEBSITE = "P41"
START_TIME = "P45"
END_TIME = "P46"
REFERENCE_URL = "P64"
RETRIEVED = "P65"
STATED_IN = "PNEW"
"""Item-valued "stated in": the publication, website or wiki a statement was taken from.
Found on Librarybase by its English label at the start of each export
(:func:`.export.resolve_stated_in`); until then :func:`stated_in_ready` is False and
nothing is written. The World News exporter looks it up the same way, so whichever runs
``create`` first makes it and the other reuses it."""
STATED_IN_LABEL = "stated in"
STATED_IN_DESCRIPTION = "source a statement was taken from; use in references"
STATED_IN_DATATYPE = "wikibase-item"
DOMAIN_NAME = "P72"
API_ENDPOINT = "P73"
AVAILABILITY = "P74"
MEDIAWIKI_VERSION = "P75"
USES_EXTENSION = "P76"
SOFTWARE_VERSION = "P77"
USES_SKIN = "P78"

# --- item types (P19 values) ---
TYPE_WIKI = "Q414"

# --- hosts (P37 values) ---
WIKIMEDIA_FOUNDATION = "Q246922"
MIRAHEZE = "Q246923"
WEIRD_GLOOP = "Q246924"
FANDOM = "Q263835"
WIKI_GG = "Q263836"
WIKIBASE_CLOUD = "Q263837"
SHOUTWIKI = "Q263838"

# --- availability status (P74 values), by collector status ---
STATUS_ITEMS: Mapping[str, str] = {
    "online": "Q263839",
    "private": "Q263840",
    "unreachable": "Q263841",
    "defunct": "Q263842",
}

# --- where each source's records are published ("stated in" values) ---
WIKIAPIARY = "Q263843"
WIKIBASE_WORLD_WIKI = "Q267657"
WIKIDATA = "Q2"
META_WIKIMEDIA = "Q249256"
META_MIRAHEZE = "Q278296"
META_WEIRDGLOOP = "Q265222"
SOURCE_ITEMS: Mapping[str, str] = {
    "wikiapiary": WIKIAPIARY,
    "wikibase-world": WIKIBASE_WORLD_WIKI,
    "wikimedia": META_WIKIMEDIA,
    "miraheze": META_MIRAHEZE,
    "wikibase-cloud": WIKIBASE_CLOUD,
    "wikigg": WIKI_GG,
    "weirdgloop": META_WEIRDGLOOP,
    "wikidata": WIKIDATA,
}
""""Stated in" item for each source: the wiki or website whose record was read.
Weird Gloop wikis found only on its homepage cite :data:`WEIRD_GLOOP` instead.
What a check learned (``siteinfo``) cites the wiki's own API URL and no item."""


def stated_in_ready() -> bool:
    return STATED_IN.startswith("P") and STATED_IN[1:].isdigit()


# --- legacy datasets (P22 values written before 2026-12-14) ---
EVERYMEDIAWIKI = "Q263850"
"""The collector's own checks."""
DATASETS: Mapping[str, str] = {
    "wikiapiary": "Q263843",
    "wikibase-world": "Q263844",
    "wikimedia": "Q263845",
    "miraheze": "Q263846",
    "wikibase-cloud": "Q263847",
    "wikigg": "Q263848",
    "weirdgloop": "Q263849",
    "wikidata": "Q2",
    "siteinfo": EVERYMEDIAWIKI,
}
"""Dataset item each source name (and ``siteinfo``) was cited by, before references
named their specific sources. Read only, to convert those references."""
LEGACY_SOURCES: Mapping[str, str] = {q: name for name, q in DATASETS.items()}
LEGACY_DATASETS = frozenset(DATASETS.values())

# Hosts implied by a listing in a farm's own directory.
SOURCE_HOSTS: Mapping[str, str] = {
    "wikimedia": WIKIMEDIA_FOUNDATION,
    "miraheze": MIRAHEZE,
    "weirdgloop": WEIRD_GLOOP,
    "wikigg": WIKI_GG,
    "wikibase-cloud": WIKIBASE_CLOUD,
}

# Hosts implied by a domain and its subdomains.
DOMAIN_HOSTS: Mapping[str, str] = {
    "miraheze.org": MIRAHEZE,
    "fandom.com": FANDOM,
    "wikia.org": FANDOM,
    "wikia.com": FANDOM,
    "wiki.gg": WIKI_GG,
    "wikibase.cloud": WIKIBASE_CLOUD,
    "shoutwiki.com": SHOUTWIKI,
}

GREGORIAN = "http://www.wikidata.org/entity/Q1985727"
