"""Write World News to Librarybase.

A run:

1. **Properties.** Each property in :data:`.lbmodel.PROPERTIES` is found by its
   English label, or created (approved by the user on 2026-12-14).
2. **Model.** Everything the promoted sites need (:func:`.lbmodel.load`): website
   items, publication stubs, and the classes, places, organizations and sources
   their statements point at. Stubs get their labels from Wikidata.
3. **Existing items.** Before anything is created, Librarybase's query service
   is asked for items that already carry a key's domain (P72) or Wikidata link
   (P1): the legacy news items Q350–Q409, EveryMediaWiki's wiki items, and items
   made by earlier runs. A key two items claim is reported and left alone.
4. **Write**, in :data:`.lbmodel.KIND_ORDER`, so every item a statement points at
   exists first: new items are created, existing ones get what they lack (see
   :mod:`.lbdiff`). An entity whose statements haven't changed since it was last
   written is skipped without being read.

With ``dry_run`` nothing is written: properties and new items get placeholder
ids, and the result counts what would be done, with sample edits.
"""

from __future__ import annotations

import logging
from collections import Counter, defaultdict
from collections.abc import Collection, Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import Engine, func, insert, select, text, update
from sqlalchemy.dialects.postgresql import insert as pg_insert

from ..http import PoliteClient
from ..librarybase.client import ENTITY_BATCH, EditConflict, LibrarybaseClient, LibrarybaseError
from ..librarybase.wb import claim_value, value_key
from ..schema import news_lb_claim, news_lb_entity, news_wd_entity
from . import lbmodel
from .lbdiff import diff
from .lbmodel import KIND_ORDER, PROPERTIES, EntitySpec, Model
from .match import _hash

log = logging.getLogger(__name__)

SUMMARY = "World News: news websites and publications ([[Project:Analytics/World_News]])"
LB_SPARQL = "https://query.librarybase.org/sparql"
LB = "https://librarybase.org/prop/direct/"
WIKIDATA_API = "https://www.wikidata.org/w/api.php"
PLACEHOLDER_ITEM = "Q0"
RECOVER_CHECKS, RECOVER_WAIT, RECOVER_SLACK = 3, 20.0, timedelta(seconds=30)


@dataclass
class ExportResult:
    properties: dict[str, str] = field(default_factory=dict)
    properties_created: list[str] = field(default_factory=list)
    entities: Counter = field(default_factory=Counter)
    matched: Counter = field(default_factory=Counter)
    created: Counter = field(default_factory=Counter)
    updated: Counter = field(default_factory=Counter)
    unchanged: int = 0
    skipped_same: int = 0
    duplicates: list[tuple[str, list[str]]] = field(default_factory=list)
    errors: list[tuple[str, str]] = field(default_factory=list)
    changes: Counter = field(default_factory=Counter)
    samples: list[dict[str, Any]] = field(default_factory=list)


# --- properties -----------------------------------------------------------------


def ensure_properties(engine: Engine, client: LibrarybaseClient, result: ExportResult, *, dry_run: bool) -> None:
    with engine.connect() as conn:
        have = dict(conn.execute(select(news_lb_entity.c.key, news_lb_entity.c.entity_id)
                                 .where(news_lb_entity.c.kind == "property")).all())
    for name, (datatype, label, description) in PROPERTIES.items():
        key = f"prop:{name}"
        if key in have:
            result.properties[key] = have[key]
            continue
        found = []
        if known := lbmodel.KNOWN_PROPERTIES.get(name):
            e = client.get(action="wbgetentities", ids=known, props="labels|datatype",
                           languages="en")["entities"].get(known, {})
            if "missing" in e or (e.get("labels", {}).get("en") or {}).get("value", "").lower() != label.lower():
                raise LibrarybaseError(f"{known} is not the {label!r} property World News expects")
            found = [{"id": known, "label": label, "datatype": e.get("datatype")}]
        if not found:
            found = [h for h in client.get(action="wbsearchentities", search=label, type="property", language="en",
                                           limit=20).get("search", [])
                     if (h.get("label") or "").lower() == label.lower()]
        if len(found) > 1:
            raise LibrarybaseError(f"Several properties are labelled {label!r}: {[h['id'] for h in found]}")
        if found:
            pid, how = found[0]["id"], "label"
            if found[0].get("datatype") and found[0]["datatype"] != datatype:
                raise LibrarybaseError(f"{pid} ({label!r}) has datatype {found[0]['datatype']}, not {datatype}")
        elif dry_run:
            result.properties_created.append(label)
            continue
        else:
            e = client.edit_entity_json(None, {
                "labels": {"en": {"language": "en", "value": label}},
                "descriptions": {"en": {"language": "en", "value": description}},
                "datatype": datatype,
            }, base_revision=None, summary=SUMMARY, new="property")
            pid, how = e["id"], "created"
            result.properties_created.append(f"{label} ({pid})")
        result.properties[key] = pid
        if not dry_run:
            with engine.begin() as conn:
                conn.execute(insert(news_lb_entity).values(key=key, entity_id=pid, kind="property", matched_by=how))


# --- Wikidata labels for stubs ------------------------------------------------------


def fetch_labels(engine: Engine, client: PoliteClient, qids: Iterable[str]) -> int:
    """Read English labels and descriptions of ``qids`` from Wikidata into ``news_wd_entity``."""
    qids = sorted(set(qids), key=lambda q: int(q[1:]))
    now = datetime.now(UTC)
    rows = []
    for i in range(0, len(qids), 50):
        body = client.get_json(WIKIDATA_API, params={
            "action": "wbgetentities", "ids": "|".join(qids[i:i + 50]), "props": "labels|descriptions",
            "languages": "en|mul", "languagefallback": "1", "format": "json"})
        for qid, e in (body.get("entities") or {}).items():
            if "missing" in e:
                continue
            label = (e.get("labels", {}).get("en") or e.get("labels", {}).get("mul") or {}).get("value")
            desc = (e.get("descriptions", {}).get("en") or {}).get("value")
            rows.append({"qid": qid, "data": {"label": label, "description": desc}})
    with engine.begin() as conn:
        for r in rows:
            stmt = pg_insert(news_wd_entity).values(qid=r["qid"], data_hash=_hash(r["data"]), data=r["data"],
                                                     first_retrieved=now, last_retrieved=now)
            conn.execute(stmt.on_conflict_do_update(index_elements=["qid", "data_hash"],
                                                    set_={"last_retrieved": now}))
    return len(rows)


def unlabelled_stubs(model: Model) -> list[str]:
    return [s.key[3:] for s in model.specs.values()
            if s.key.startswith("wd:") and s.kind != "publication" and not s.label]


# --- existing items ------------------------------------------------------------------


def _sparql(client: PoliteClient, query: str) -> list[dict]:
    body = client.get_json(LB_SPARQL, params={"query": query}, headers={"Accept": "application/sparql-results+json"})
    return (body.get("results") or {}).get("bindings", [])


def existing_items(client: PoliteClient, model: Model) -> dict[tuple[str, Any], set[str]]:
    """(property, value key) -> Librarybase items that carry it, for every match value in ``model``."""
    wanted: dict[str, set] = defaultdict(set)
    for spec in model.specs.values():
        for prop, key in spec.match_values:
            wanted[prop].add(key)
    found: dict[tuple[str, Any], set[str]] = defaultdict(set)
    if wanted.get("P1"):
        for row in _sparql(client, f"SELECT ?item ?v WHERE {{ ?item <{LB}P1> ?v . "
                                   "FILTER(CONTAINS(STR(?v), 'wikidata.org/')) }"):
            key = value_key({"type": "string", "value": row["v"]["value"]})
            if key in wanted["P1"]:
                found[("P1", key)].add(row["item"]["value"].rsplit("/", 1)[-1])
    domains = sorted(wanted.get("P72", ()))
    for i in range(0, len(domains), 300):
        values = " ".join(f'"{d}"' for d in domains[i:i + 300])
        for row in _sparql(client, f"SELECT ?item ?v WHERE {{ VALUES ?v {{ {values} }} ?item <{LB}P72> ?v }}"):
            found[("P72", row["v"]["value"])].add(row["item"]["value"].rsplit("/", 1)[-1])
    return found


def linked_items(lb: LibrarybaseClient, wanted: set) -> dict[tuple[str, Any], set[str]]:
    """Wikidata links of items that have one and no domain, read item by item.

    The query service misses items (Q405 and most of the older news items were absent
    on 2026-12-14), so this doesn't rely on it. Items with a domain (P72) are
    EveryMediaWiki's wiki items, which :func:`everymediawiki_items` finds locally."""
    found: dict[tuple[str, Any], set[str]] = defaultdict(set)
    for qid, entity in lb.entities(lb.search("haswbstatement:P1 -haswbstatement:P72")):
        for c in (entity or {}).get("claims", {}).get("P1", []):
            key = value_key(claim_value(c))
            if key in wanted:
                found[("P1", key)].add(qid)
    return found


def everymediawiki_items(engine: Engine, model: Model) -> dict[tuple[str, Any], set[str]]:
    """Items EveryMediaWiki made or linked, by the domains and Wikidata items of their wikis."""
    found: dict[tuple[str, Any], set[str]] = defaultdict(set)
    with engine.connect() as conn:
        for r in conn.execute(text("""
            SELECT DISTINCT d.domain_key AS value, i.qid FROM lb_item i JOIN wiki_domain d ON d.wiki_id = i.wiki_id
            WHERE d.path = ''
        """)):
            found[("P72", r.value)].add(r.qid)
        for r in conn.execute(text("""
            SELECT DISTINCT l.source_id AS value, i.qid FROM lb_item i JOIN source_listing l ON l.wiki_id = i.wiki_id
            WHERE l.source = 'wikidata' AND l.source_id NOT LIKE '%#%'
        """)):
            found[("P1", value_key({"type": "string", "value": lbmodel.wikidata_url(r.value)}))].add(r.qid)
    wanted = {mv for spec in model.specs.values() for mv in spec.match_values}
    return {k: v for k, v in found.items() if k in wanted}


def map_existing(engine: Engine, client: PoliteClient, lb: LibrarybaseClient, model: Model,
                 result: ExportResult, *, dry_run: bool) -> dict[str, str]:
    """Key -> Librarybase item, from earlier runs and from items found on Librarybase: through
    the query service, the search index, and EveryMediaWiki's own records."""
    with engine.connect() as conn:
        mapping = dict(conn.execute(select(news_lb_entity.c.key, news_lb_entity.c.entity_id)
                                    .where(news_lb_entity.c.kind != "property")).all())
    found = existing_items(client, model)
    links = {v for spec in model.specs.values() for p, v in spec.match_values if p == "P1"}
    for extra in (linked_items(lb, links), everymediawiki_items(engine, model)):
        for k, v in extra.items():
            found.setdefault(k, set()).update(v)
    claimed_by: dict[str, list[str]] = defaultdict(list)
    new_rows = []
    for spec in model.specs.values():
        if spec.key in mapping:
            continue
        items: set[str] = set()
        how = None
        for prop, value in spec.match_values:
            hits = found.get((prop, value), set())
            if hits and how is None:
                how = prop
            items |= hits
        if len(items) > 1:
            result.duplicates.append((spec.key, sorted(items)))
            continue
        if items:
            qid = items.pop()
            claimed_by[qid].append(spec.key)
            mapping[spec.key] = qid
            result.matched[spec.kind] += 1
            new_rows.append({"key": spec.key, "entity_id": qid, "kind": spec.kind, "matched_by": how})
    for qid, keys in claimed_by.items():
        if len(keys) > 1:  # one item for several keys: leave all of them alone
            result.duplicates.append((f"{qid} is claimed by", sorted(keys)))
            for k in keys:
                mapping.pop(k, None)
            new_rows = [r for r in new_rows if r["key"] not in keys]
    if new_rows and not dry_run:
        with engine.begin() as conn:
            conn.execute(pg_insert(news_lb_entity).values(new_rows).on_conflict_do_nothing())
    return mapping


# --- writing ---------------------------------------------------------------------------


def export(engine: Engine, client: LibrarybaseClient, sources: PoliteClient, *, dry_run: bool = False,
           limit: int | None = None, kinds: Collection[str] | None = None, site_ids: Collection[int] | None = None,
           force: bool = False, samples: int = 3) -> ExportResult:
    """Write the promoted sites and everything they point at. ``limit`` counts items created
    or edited; ``kinds`` limits the run to some kinds (the items they point at must exist)."""
    result = ExportResult()
    ensure_properties(engine, client, result, dry_run=dry_run)
    with engine.connect() as conn:
        model = lbmodel.load(conn, site_ids)
    if missing := unlabelled_stubs(model):
        log.info("Reading labels of %d Wikidata entities", len(missing))
        fetch_labels(engine, sources, missing)
        with engine.connect() as conn:
            model = lbmodel.load(conn, site_ids)
    for spec in model.specs.values():
        result.entities[spec.kind] += 1
    mapping = map_existing(engine, sources, client, model, result, dry_run=dry_run)
    duplicate_keys = {k for k, _ in result.duplicates}
    with engine.connect() as conn:
        ours = set(conn.execute(select(news_lb_claim.c.claim_id)).scalars())
        hashes = dict(conn.execute(select(news_lb_entity.c.key, news_lb_entity.c.exported_hash)).all())

    def resolve(key: str) -> str | None:
        if key.startswith("lb:"):
            return key[3:]
        if key.startswith("prop:"):
            return result.properties.get(key) or (f"P_{key[5:]}" if dry_run else None)
        return mapping.get(key) or (PLACEHOLDER_ITEM if dry_run and key in model.specs else None)

    latest = {lbmodel.LANGUAGE_CODE, resolve(lbmodel.REDIRECTS_TO)}
    languages = client.monolingual_languages()
    is_ours = lambda claim: claim.get("id") in ours  # noqa: E731
    written = 0
    sampled: Counter = Counter()
    by_kind = model.by_kind()
    for kind in KIND_ORDER:
        if kinds and kind not in kinds:
            continue
        specs = sorted(by_kind.get(kind, []), key=lambda s: s.key)
        for start in range(0, len(specs), ENTITY_BATCH):
            if limit is not None and written >= limit:
                return result
            batch = [s for s in specs[start:start + ENTITY_BATCH] if s.key not in duplicate_keys]
            rendered = {s.key: lbmodel.render(s, resolve, languages) for s in batch}
            digests = {s.key: lbmodel.digest(s, rendered[s.key]) for s in batch}
            to_read = [mapping[s.key] for s in batch if s.key in mapping
                       and (force or hashes.get(s.key) != digests[s.key])]
            entities = dict(client.entities(to_read)) if to_read else {}
            for spec in batch:
                if limit is not None and written >= limit:
                    return result
                qid = mapping.get(spec.key)
                if qid and qid not in to_read:
                    result.skipped_same += 1
                    continue
                if qid and entities.get(qid) is None:
                    result.errors.append((spec.key, f"{qid} does not exist on Librarybase"))
                    continue
                edit = diff(rendered[spec.key], spec.label, spec.description, entities.get(qid) if qid else None,
                            is_ours, latest)
                if not edit:
                    result.unchanged += 1
                    if not dry_run:
                        _record(engine, spec.key, digests[spec.key], None)
                    continue
                result.changes.update(edit.counts)
                if dry_run:
                    (result.updated if qid else result.created)[kind] += 1
                    if sampled[kind] < samples:
                        sampled[kind] += 1
                        result.samples.append({"key": spec.key, "kind": kind, "item": qid or "(new)",
                                               "data": edit.data()})
                    written += 1
                    continue
                try:
                    if qid:
                        _update(engine, client, spec, qid, rendered[spec.key], digests[spec.key], edit,
                                entities[qid], is_ours, latest, ours)
                        result.updated[kind] += 1
                    else:
                        mapping[spec.key] = _create(engine, client, spec, edit, digests[spec.key], ours)
                        result.created[kind] += 1
                    written += 1
                except LibrarybaseError as exc:
                    log.error("%s: %s", spec.key, exc)
                    result.errors.append((spec.key, str(exc)))
                    if exc.code in ("uncertain", "assertuserfailed", "permissiondenied", "blocked"):
                        raise
            log.info("World News export: %s created, %s updated so far",
                     sum(result.created.values()), sum(result.updated.values()))
    return result


def _record(engine: Engine, key: str, digest: str, revision: int | None) -> None:
    values: dict[str, Any] = {"exported_hash": digest, "exported_at": func.now()}
    if revision is not None:
        values["revision"] = revision
    with engine.begin() as conn:
        conn.execute(update(news_lb_entity).where(news_lb_entity.c.key == key).values(**values))


def _claim_ids(entity: dict) -> set[str]:
    return {c["id"] for cs in (entity.get("claims") or {}).values() for c in cs if "id" in c}


def _own(engine: Engine, before: dict | None, after: dict, ours: set[str]) -> None:
    """Record the claims an edit made as ours."""
    new = []
    old = _claim_ids(before or {})
    for prop, cs in (after.get("claims") or {}).items():
        for c in cs:
            if c.get("id") and c["id"] not in old:
                new.append({"claim_id": c["id"], "entity_id": after["id"], "property": prop})
    if new:
        with engine.begin() as conn:
            conn.execute(pg_insert(news_lb_claim).values(new).on_conflict_do_nothing())
        ours.update(r["claim_id"] for r in new)


def _update(engine, client, spec: EntitySpec, qid, statements, digest, edit, entity, is_ours, latest, ours) -> None:
    try:
        saved = client.edit_entity_json(qid, edit.data(), base_revision=entity.get("lastrevid"), summary=SUMMARY)
    except EditConflict:
        (_, entity), = client.entities([qid])
        edit = diff(statements, spec.label, spec.description, entity, is_ours, latest)
        if not edit:
            _record(engine, spec.key, digest, None)
            return
        saved = client.edit_entity_json(qid, edit.data(), base_revision=entity.get("lastrevid"), summary=SUMMARY)
    _own(engine, entity, saved, ours)
    _record(engine, spec.key, digest, int(saved["lastrevid"]))


def _create(engine, client, spec: EntitySpec, edit, digest, ours) -> str:
    data = edit.data()
    saved = None
    for attempt in (1, 2, 3):
        since = datetime.now(UTC) - RECOVER_SLACK
        try:
            saved = client.edit_entity_json(None, data, base_revision=None, summary=SUMMARY)
            break
        except LibrarybaseError as exc:
            if exc.code == "modification-failed" and "description" in str(exc) and attempt == 1 \
                    and spec.key.startswith("wd:"):
                # Another item has this label and description: say which Wikidata entity this is.
                data.setdefault("descriptions", {})["en"] = {
                    "language": "en", "value": f"{spec.description} (Wikidata {spec.key[3:]})"[:250]}
                continue
            if exc.code != "uncertain":
                raise
            saved = _find_creation(client, spec, since)
            if saved:
                log.warning("%s: %s; it did save, as %s", spec.key, exc, saved["id"])
                break
            if attempt == 3:
                raise
    assert saved is not None
    with engine.begin() as conn:
        conn.execute(pg_insert(news_lb_entity).values(
            key=spec.key, entity_id=saved["id"], kind=spec.kind, matched_by="created",
            exported_hash=digest, exported_at=func.now(), revision=int(saved["lastrevid"])
        ).on_conflict_do_nothing())
    _own(engine, None, saved, ours)
    return saved["id"]


def _find_creation(client: LibrarybaseClient, spec: EntitySpec, since: datetime) -> dict | None:
    """The item an uncertain create made, found by its domain or Wikidata link."""
    wanted = set(spec.match_values)
    for check in range(RECOVER_CHECKS):
        if check:
            client.wait(RECOVER_WAIT)
        made = client.creations_since(since)
        fits = [e for _, e in client.entities(made) if e is not None and wanted & {
            (p, value_key(claim_value(c))) for p in ("P1", "P72") for c in e.get("claims", {}).get(p, [])}]
        if len(fits) > 1:
            raise LibrarybaseError(f"An uncertain create left several items for {spec.key}", "uncertain")
        if fits:
            return fits[0]
    return None
