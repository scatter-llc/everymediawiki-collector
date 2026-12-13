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
INTERNET_ARCHIVE_ID = "P24"
DATABASE_CODE = "P34"
TITLE = "P35"
HOST = "P37"
OFFICIAL_WEBSITE = "P41"
START_TIME = "P45"
END_TIME = "P46"
RETRIEVED = "P65"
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

# --- datasets (P22 values) ---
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
"""Dataset item for each source name (and ``siteinfo``, what a check learned)."""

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
