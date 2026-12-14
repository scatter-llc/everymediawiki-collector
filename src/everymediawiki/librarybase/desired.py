"""What a wiki's Librarybase item should say, built from the collector's tables.

:func:`load` reads what is known about some wikis; :func:`build` turns one
wiki's record into the label, description and statements its item should
carry. Every statement is referenced to the dataset it came from: a source's
listing, or ``siteinfo`` (EveryMediaWiki's own check).
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Collection, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from urllib.parse import urlsplit

from sqlalchemy import Connection, select

from ..schema import component, source_listing, wiki, wiki_component, wiki_domain, wiki_fact
from . import components, ids
from .wb import ComponentUse, Statement, clean, day, item, reference, string, text

LABEL_MAX = 250
FACTS = ("sitename", "lang", "server", "mw_version")
ID_LISTINGS = ("wikimedia", "miraheze")
"""Sources whose listing id is the wiki's database name."""


@dataclass
class WikiRecord:
    id: int
    status: str
    status_changed_at: datetime
    last_checked_at: datetime | None
    last_success_at: datetime | None
    api_url: str | None
    site_name: str | None
    domains: list[dict] = field(default_factory=list)
    """wiki_domain rows: domain, domain_key, path, learned_from, last_seen."""
    listings: list[dict] = field(default_factory=list)
    """source_listing rows: source, source_id, raw, last_seen."""
    facts: dict[str, Any] = field(default_factory=dict)
    components: list[dict] = field(default_factory=list)
    """wiki_component rows joined to component: kind, name, version, url, valid_from, valid_to."""


@dataclass
class WikiExport:
    wiki_id: int
    label: str | None
    description: str
    statements: list[Statement]
    uses: list[ComponentUse]

    def digest(self) -> str:
        """Stable hash of everything but references and the label."""
        body = [s.signature() for s in self.statements] + [u.signature() for u in self.uses]
        body.sort(key=lambda x: json.dumps(x, default=str))
        return hashlib.sha256(json.dumps(body, default=str).encode()).hexdigest()


def load(conn: Connection, wiki_ids: Collection[int]) -> list[WikiRecord]:
    """Read everything the export needs about ``wiki_ids``."""
    ids_ = list(wiki_ids)
    if not ids_:
        return []
    records = {
        r.id: WikiRecord(r.id, r.status, r.status_changed_at, r.last_checked_at, r.last_success_at,
                         r.api_url, r.site_name)
        for r in conn.execute(select(
            wiki.c.id, wiki.c.status, wiki.c.status_changed_at, wiki.c.last_checked_at,
            wiki.c.last_success_at, wiki.c.api_url, wiki.c.site_name,
        ).where(wiki.c.id.in_(ids_)))
    }
    for r in conn.execute(select(
        wiki_domain.c.wiki_id, wiki_domain.c.domain, wiki_domain.c.domain_key, wiki_domain.c.path,
        wiki_domain.c.learned_from, wiki_domain.c.last_seen,
    ).where(wiki_domain.c.wiki_id.in_(ids_)).order_by(wiki_domain.c.id)):
        records[r.wiki_id].domains.append(dict(r._mapping))
    for r in conn.execute(select(
        source_listing.c.wiki_id, source_listing.c.source, source_listing.c.source_id,
        source_listing.c.raw, source_listing.c.last_seen,
    ).where(source_listing.c.wiki_id.in_(ids_)).order_by(source_listing.c.id)):
        records[r.wiki_id].listings.append(dict(r._mapping))
    for r in conn.execute(select(wiki_fact.c.wiki_id, wiki_fact.c.key, wiki_fact.c.value).where(
        wiki_fact.c.wiki_id.in_(ids_), wiki_fact.c.valid_to.is_(None), wiki_fact.c.key.in_(FACTS),
    )):
        records[r.wiki_id].facts[r.key] = r.value
    for r in conn.execute(select(
        wiki_component.c.wiki_id, component.c.kind, component.c.name, component.c.version, component.c.url,
        wiki_component.c.valid_from, wiki_component.c.valid_to,
    ).join(component, component.c.id == wiki_component.c.component_id).where(
        wiki_component.c.wiki_id.in_(ids_), component.c.kind.in_(components.KINDS),
    )):
        records[r.wiki_id].components.append(dict(r._mapping))
    return [records[i] for i in ids_ if i in records]


def host_of(record: WikiRecord) -> tuple[str, str] | None:
    """(host item, dataset that says so), from a farm's own listing or else the domain."""
    for listing in record.listings:
        if host := ids.SOURCE_HOSTS.get(listing["source"]):
            return host, ids.DATASETS[listing["source"]]
    for d in record.domains:
        for suffix, host in ids.DOMAIN_HOSTS.items():
            if d["domain_key"] == suffix or d["domain_key"].endswith("." + suffix):
                return host, ids.EVERYMEDIAWIKI
    return None


TRUSTED_LOCATIONS = frozenset({"siteinfo", *ids.SOURCE_HOSTS})
"""Where a location is known to be the wiki's own: the wiki reported it, or its farm's
directory lists it. Other sources also name old domains that now redirect, or a
project's portal (wikipedia.org)."""


def answering(domains: list[dict]) -> list[dict]:
    """The locations to publish: the trusted ones, or every one if none is."""
    trusted = [d for d in domains if d["learned_from"] in TRUSTED_LOCATIONS]
    if not trusted:
        return domains
    keep = {(d["domain_key"], d["path"]) for d in trusted}
    return [d for d in domains if (d["domain_key"], d["path"]) in keep]


def location(d: Mapping) -> str:
    """The P72 value: the domain key, with the path for wikis that share a host."""
    return d["domain_key"] + (d["path"] or "")


def primary_location(record: WikiRecord) -> str | None:
    """Where the wiki is: the location its server answers on, else the first one recorded."""
    server = record.facts.get("server") or ""
    host = server.split("//", 1)[-1].split("/", 1)[0].lower()
    for d in record.domains:
        if d["domain"] == host:
            return location(d)
    return location(record.domains[0]) if record.domains else None


def website(record: WikiRecord) -> str | None:
    """The wiki's own address: its canonical server, plus its path when it shares a host."""
    server = record.facts.get("server")
    if not isinstance(server, str) or not server:
        return None
    if server.startswith("//"):
        server = "https:" + server
    server = server.rstrip("/")
    parts = urlsplit(server)
    if parts.scheme not in ("http", "https") or not parts.hostname or " " in server:
        return None  # a misconfigured $wgServer, such as "True"
    host = parts.hostname
    for d in record.domains:
        if d["domain"] == host and d["path"]:
            return server + d["path"]
    return server


def build(record: WikiRecord, component_map: Mapping[str, str],
          languages: Collection[str] | None = None) -> WikiExport:
    """The item ``record`` should have. ``languages`` are the codes Librarybase accepts for
    monolingual text; a wiki in any other language gets its title tagged ``und``."""
    checked = (reference(ids.EVERYMEDIAWIKI, record.last_success_at),)
    statements: list[Statement] = [Statement(ids.ITEM_TYPE, item(ids.TYPE_WIKI))]

    # P72: the locations the wiki answers on, cited to each source that gave them.
    by_location: dict[str, dict[str, datetime]] = {}
    for d in answering(record.domains):
        refs = by_location.setdefault(location(d), {})
        dataset = ids.DATASETS.get(d["learned_from"], ids.EVERYMEDIAWIKI)
        seen = d["last_seen"]
        if dataset not in refs or (seen and refs[dataset] and seen > refs[dataset]):
            refs[dataset] = seen
    for loc, refs in by_location.items():
        statements.append(Statement(ids.DOMAIN_NAME, string(loc), references=tuple(
            reference(ds, seen) for ds, seen in sorted(refs.items()))))

    if record.last_success_at is not None:
        if record.api_url:
            statements.append(Statement(ids.API_ENDPOINT, string(record.api_url), references=checked))
        if url := website(record):
            statements.append(Statement(ids.OFFICIAL_WEBSITE, string(url), references=checked))
        name = _name(record)
        if name:
            lang = str(record.facts.get("lang") or "und")
            if languages is not None and lang not in languages:
                lang = "und"
            statements.append(Statement(ids.TITLE, text(name, lang), references=checked))
        if version := record.facts.get("mw_version"):
            statements.append(Statement(ids.MEDIAWIKI_VERSION, string(str(version)), references=checked))

    if host := host_of(record):
        qid, dataset = host
        seen = record.last_success_at if dataset == ids.EVERYMEDIAWIKI else _seen(record, dataset)
        statements.append(Statement(ids.HOST, item(qid), references=(reference(dataset, seen),)))

    for listing in record.listings:
        source, sid, raw = listing["source"], listing["source_id"], listing["raw"] or {}
        ref = (reference(ids.DATASETS[source], listing["last_seen"]),) if source in ids.DATASETS else ()
        if source in ID_LISTINGS:
            statements.append(Statement(ids.DATABASE_CODE, string(sid), references=ref))
        elif source == "wikidata" and "#" not in sid:
            # Q1#host is one of several websites of Q1: that item describes more than this wiki.
            statements.append(Statement(ids.EXACT_MATCH, string(f"http://www.wikidata.org/entity/{sid}"),
                                        references=ref))
        elif source == "wikibase-world":
            statements.append(Statement(ids.EXACT_MATCH, string(f"https://wikibase.world/entity/{sid}"),
                                        references=ref))
            for url in raw.get("exact_match") or ():
                statements.append(Statement(ids.EXACT_MATCH, string(url), references=ref))
        elif source == "wikiapiary":
            ia = (raw.get("template") or {}).get("Internet Archive identifier")
            if ia and str(ia).strip():
                statements.append(Statement(ids.INTERNET_ARCHIVE_ID, string(str(ia).strip()), references=ref))

    if record.status in ids.STATUS_ITEMS:
        statements.append(Statement(
            ids.AVAILABILITY, item(ids.STATUS_ITEMS[record.status]),
            qualifiers=((ids.START_TIME, day(record.status_changed_at)),),
            references=(reference(ids.EVERYMEDIAWIKI, record.last_checked_at),),
        ))

    statements = _dedupe(statements)
    uses = component_uses(record, component_map, checked)
    name = _name(record)
    where = primary_location(record) or f"wiki {record.id}"
    return WikiExport(
        wiki_id=record.id,
        label=name[:LABEL_MAX].rstrip() if name else None,
        description=f"MediaWiki wiki at {where}",
        statements=statements,
        uses=uses,
    )


def component_uses(record: WikiRecord, component_map: Mapping[str, str], refs) -> list[ComponentUse]:
    """Extensions and skins in use now, and those whose use ended (with when), by item.
    Components without a Librarybase item are left out."""
    current: dict[tuple[str, str], str | None] = {}
    ended: dict[tuple[str, str], datetime] = {}
    for c in sorted(record.components, key=lambda c: c["valid_from"]):
        qid = components.resolve(component_map, c["kind"], c["name"], c["url"])
        if qid is None:
            continue
        prop = ids.USES_EXTENSION if c["kind"] == "extension" else ids.USES_SKIN
        if c["valid_to"] is None:
            # Two names for one item (SocialProfile's parts): keep a version if any has one.
            current[(prop, qid)] = current.get((prop, qid)) or c["version"]
        else:
            ended[(prop, qid)] = max(c["valid_to"], ended.get((prop, qid), c["valid_to"]))
    uses = [ComponentUse(p, q, v, None, refs) for (p, q), v in current.items()]
    uses += [ComponentUse(p, q, None, when, refs) for (p, q), when in ended.items() if (p, q) not in current]
    uses.sort(key=lambda u: (u.prop, int(u.qid[1:])))
    return uses


def _name(record: WikiRecord) -> str | None:
    """The wiki's name with its whitespace folded, or None when nothing is left."""
    for name in (record.facts.get("sitename"), record.site_name):
        if isinstance(name, str) and clean(name):
            return clean(name)
    return None


def _seen(record: WikiRecord, dataset: str) -> datetime | None:
    for listing in record.listings:
        if ids.DATASETS.get(listing["source"]) == dataset:
            return listing["last_seen"]
    return None


def _dedupe(statements: Iterable[Statement]) -> list[Statement]:
    """One statement per (property, value): references of repeats are merged."""
    out: dict[tuple, Statement] = {}
    for s in statements:
        k = (s.prop, s.key, tuple(sorted((p, str(v)) for p, v in s.qualifiers)))
        if k in out:
            have = out[k]
            have.references = have.references + tuple(r for r in s.references if r not in have.references)
        else:
            out[k] = s
    return list(out.values())
