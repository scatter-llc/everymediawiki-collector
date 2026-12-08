"""Parse a wiki's own ``siteinfo`` (and ``smwinfo``) responses.

Only values that describe the wiki are kept as facts. Fields that change on
every request (``time``, ``max-page-id``) or every deployment (``git-hash``) are
left out, so an unchanged wiki produces unchanged facts.

The database version is cut to major.minor (see :func:`db_version`).

Component versions come from the ``version`` field only. Wikimedia wikis give
no ``version`` but a ``vcs-version`` git hash that changes on every weekly
deployment; recording it would rewrite every extension record each week. The
deployment shows up in ``mw_version`` instead.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

SIPROP = "general|statistics|extensions|skins|libraries|namespaces|interwikimap"

SMW_INFO = "propcount|usedpropcount|declaredpropcount|proppagecount|querycount|querysize|conceptcount|subobjectcount|errorcount|formatcount"
SMW_EXTENSION_NAMES = frozenset({"Semantic MediaWiki", "SemanticMediaWiki"})

# siteinfo "general" key -> fact key
GENERAL_FACTS = {
    "generator": "generator",
    "phpversion": "php_version",
    "phpsapi": "php_sapi",
    "dbtype": "db_type",
    "dbversion": "db_version",
    "lang": "lang",
    "server": "server",
    "servername": "server_name",
    "sitename": "sitename",
    "scriptpath": "script_path",
    "articlepath": "article_path",
    "base": "main_page_url",
    "mainpage": "main_page",
    "logo": "logo",
    "favicon": "favicon",
    "wikiid": "wiki_id",
    "timezone": "timezone",
    "case": "case",
}

STATISTICS = {
    "pages": "pages",
    "articles": "articles",
    "edits": "edits",
    "images": "images",
    "users": "users",
    "activeusers": "active_users",
    "admins": "admins",
    "jobs": "jobs",
}

# API errors that mean "this is a MediaWiki that won't let anonymous readers in".
PRIVATE_ERRORS = frozenset({"readapidenied"})


class NotMediaWiki(ValueError):
    """The response is not a MediaWiki siteinfo answer."""


@dataclass
class Component:
    kind: str  # extension | skin | library
    name: str
    version: str | None
    url: str | None

    @property
    def key(self) -> tuple[str, str, str | None, str | None]:
        return (self.kind, self.name, self.version, self.url)


@dataclass
class SiteInfo:
    facts: dict[str, Any]
    components: list[Component]
    statistics: dict[str, int]
    location_url: str | None
    """An API URL built from the wiki's own ``server`` and ``scriptpath``."""
    has_smw: bool = False
    extra: dict[str, Any] = field(default_factory=dict)


def _text(value: Any) -> str | None:
    if value is None or value is False:
        return None
    text = str(value).strip()
    return text or None


def _flag(value: Any) -> bool:
    """formatversion=2 gives booleans; formatversion=1 gives "" for true and omits false."""
    return value is True or value == ""


def db_version(value: Any) -> str | None:
    """Major.minor and flavour only, e.g. ``10.11.16-MariaDB-log`` -> ``10.11 (MariaDB)``.

    Replicated sites answer from different database servers whose patch versions
    differ (seen on Wikimedia: 10.11.16 and 10.11.18 a minute apart), which would
    make the full version change on almost every check.
    """
    text = _text(value)
    if text is None:
        return None
    match = re.match(r"^(\d+)(?:\.(\d+))?", text)
    if not match:
        return text
    version = match.group(1) + (f".{match.group(2)}" if match.group(2) else "")
    return f"{version} (MariaDB)" if "mariadb" in text.lower() else version


def mw_version(generator: str | None) -> str | None:
    if not generator:
        return None
    match = re.match(r"^MediaWiki\s+(\S+)", generator)
    return match.group(1) if match else None


def parse_siteinfo(body: Any) -> SiteInfo:
    if not isinstance(body, dict):
        raise NotMediaWiki("response is not a JSON object")
    query = body.get("query")
    general = query.get("general") if isinstance(query, dict) else None
    if not isinstance(general, dict) or not str(general.get("generator", "")).startswith("MediaWiki"):
        raise NotMediaWiki("no MediaWiki generator in siteinfo")

    facts: dict[str, Any] = {}
    for src, key in GENERAL_FACTS.items():
        value = _text(general.get(src))
        if value is not None:
            facts[key] = value
    facts["mw_version"] = mw_version(general.get("generator"))
    facts["db_version"] = db_version(general.get("dbversion"))
    if "readonly" in general:
        facts["readonly"] = _flag(general["readonly"])
        if facts["readonly"] and _text(general.get("readonlyreason")):
            facts["readonly_reason"] = _text(general["readonlyreason"])

    components: dict[tuple, Component] = {}
    has_smw = False
    for ext in query.get("extensions") or []:
        name = _text(ext.get("name"))
        if not name:
            continue
        kind = "skin" if ext.get("type") == "skin" else "extension"
        c = Component(kind, name, _text(ext.get("version")), _text(ext.get("url")))
        components.setdefault(c.key, c)
        has_smw = has_smw or name in SMW_EXTENSION_NAMES
    for lib in query.get("libraries") or []:
        name = _text(lib.get("name"))
        if name:
            c = Component("library", name, _text(lib.get("version")), None)
            components.setdefault(c.key, c)

    skins = query.get("skins")
    if isinstance(skins, list):
        facts["skins"] = sorted(s["code"] for s in skins if s.get("code") and not _flag(s.get("unusable", False)))
        default = next((s.get("code") for s in skins if _flag(s.get("default", False))), None)
        if default:
            facts["default_skin"] = default

    namespaces = query.get("namespaces")
    if isinstance(namespaces, dict):
        facts["namespaces"] = {
            str(ns.get("id", k)): {"name": ns.get("name", ns.get("*")), "canonical": ns.get("canonical"),
                                   "content": _flag(ns.get("content", False))}
            for k, ns in namespaces.items()
        }

    interwiki = query.get("interwikimap")
    if isinstance(interwiki, list):
        # Prefix -> URL only: compact, and the part that tells which wikis link where.
        facts["interwikimap"] = {i["prefix"]: i.get("url") for i in interwiki if i.get("prefix")}

    statistics: dict[str, int] = {}
    stats = query.get("statistics") or {}
    for src, key in STATISTICS.items():
        try:
            statistics[key] = int(stats[src])
        except (KeyError, TypeError, ValueError):
            continue

    location_url = None
    server = _text(general.get("server"))
    if server:
        if server.startswith("//"):
            server = "https:" + server
        location_url = server.rstrip("/") + (_text(general.get("scriptpath")) or "") + "/api.php"

    facts = {k: v for k, v in facts.items() if v is not None}
    return SiteInfo(facts, list(components.values()), statistics, location_url, has_smw)


def api_error(body: Any) -> str | None:
    if isinstance(body, dict) and isinstance(body.get("error"), dict):
        return str(body["error"].get("code") or "unknown")
    return None


def parse_smwinfo(body: Any) -> dict[str, Any] | None:
    info = body.get("info") if isinstance(body, dict) else None
    return info if isinstance(info, dict) else None
