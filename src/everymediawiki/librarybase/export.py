"""Match wikis to Librarybase items, and write what the collector knows to them.

``match`` links existing wiki items (P19 = wiki) to the collector's wikis by
domain (P72), website (P41), exact match (P1) or database code (P34).
``export`` then brings each linked item up to date and creates items for
online wikis that have none.
"""

from __future__ import annotations

import logging
from urllib.parse import urlsplit
from collections import Counter
from collections.abc import Callable, Collection, Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

from sqlalchemy import Engine, func, select, text, update
from sqlalchemy.dialects.postgresql import insert

from ..domains import InvalidDomain, locate
from ..schema import lb_item, source_listing, wiki
from . import components, desired, ids, owned
from .client import EditConflict, LibrarybaseClient, LibrarybaseError
from .diff import Edit, diff
from .wb import claim_value, value_key

log = logging.getLogger(__name__)

SUMMARY = "EveryMediaWiki: wiki export"
BATCH = 50
RECOVER_CHECKS = 4
RECOVER_WAIT = 30.0
"""After an uncertain create: how often, and how far apart, to look for the item it may have made."""
RECOVER_SLACK = timedelta(minutes=2)
"""Looked for from this long before the request, for clock skew between us and the server."""
SAME_WIKI_PROPS = (ids.DOMAIN_NAME, ids.OFFICIAL_WEBSITE, ids.API_ENDPOINT)
DBNAME_SOURCES = {ids.WIKIMEDIA_FOUNDATION: ("wikimedia",), ids.MIRAHEZE: ("miraheze",)}


# --- matching ---

@dataclass
class MatchResult:
    items: int = 0
    already: int = 0
    matched: dict[str, int] = field(default_factory=dict)
    """qid -> wiki id, newly linked."""
    by: Counter = field(default_factory=Counter)
    ambiguous: list[tuple[str, list[int]]] = field(default_factory=list)
    """Items whose statements point at more than one wiki."""
    taken: list[tuple[str, int]] = field(default_factory=list)
    """Items that point at a wiki another item is already linked to."""
    unmatched: list[str] = field(default_factory=list)

    @property
    def claimed(self) -> set[int]:
        """Wikis an unlinked item points at: no new item is made for them."""
        return {w for _, ws in self.ambiguous for w in ws}


MATCH_PROPS = (ids.DOMAIN_NAME, ids.OFFICIAL_WEBSITE, ids.DATABASE_CODE, ids.HOST, "P38", ids.EXACT_MATCH)
"""Properties a wiki item is found by. This Librarybase's search finds items that have a
property but not by its value, so items with any of these are read and filtered here."""


WIKI_PROPS = frozenset({ids.DATABASE_CODE, ids.HOST, "P38", ids.DOMAIN_NAME})
"""Q414 ("container") types journals and conference series too. An item is taken for a
wiki only if it also has one of these: a host, wiki family, database code or domain."""


def _is_wiki(entity: dict) -> bool:
    return (any(v.get("id") == ids.TYPE_WIKI for v in _values(entity, ids.ITEM_TYPE))
            and bool(WIKI_PROPS & set(entity.get("claims", {}))))


def _site_root(url: str) -> bool:
    """A site's own address (``https://x.org`` or ``https://x.org/``), not a page on it."""
    try:
        return urlsplit(url.strip()).path in ("", "/")
    except ValueError:
        return False


def _values(entity: dict, prop: str) -> list:
    return [claim_value(c)["value"] for c in entity.get("claims", {}).get(prop, []) if claim_value(c)]


def _holder(conn, key: tuple[str, str]) -> set[int]:
    return set(conn.execute(text(
        "SELECT DISTINCT wiki_id FROM wiki_domain WHERE domain_key = :d AND path = :p"),
        {"d": key[0], "p": key[1]}).scalars())


def candidates(conn, entity: dict) -> dict[str, set[int]]:
    """Wikis each kind of statement on ``entity`` points at, by property."""
    found: dict[str, set[int]] = {}
    for value in _values(entity, ids.DOMAIN_NAME):
        domain, _, path = value.partition("/")
        found.setdefault(ids.DOMAIN_NAME, set()).update(_holder(conn, (domain.lower(), f"/{path}" if path else "")))
    for value in _values(entity, ids.OFFICIAL_WEBSITE):
        if not _site_root(value):
            continue
        try:
            found.setdefault(ids.OFFICIAL_WEBSITE, set()).update(_holder(conn, locate(value).key))
        except InvalidDomain:
            pass
    for value in _values(entity, ids.EXACT_MATCH):
        key = value_key({"type": "string", "value": value})
        source, sid = None, key.rsplit("/", 1)[-1]
        if key.startswith("www.wikidata.org/entity/"):
            source = "wikidata"
        elif key.startswith("wikibase.world/entity/"):
            source = "wikibase-world"
        if source:
            q = select(source_listing.c.wiki_id).where(source_listing.c.source == source,
                                                       source_listing.c.source_id == sid)
        else:
            q = text("SELECT wiki_id FROM source_listing WHERE source = 'wikibase-world' "
                     "AND raw->'exact_match' ?| CAST(:urls AS text[])").bindparams(
                urls=[f"http://{key}", f"https://{key}"])
        found.setdefault(ids.EXACT_MATCH, set()).update(
            w for w in conn.execute(q).scalars() if w is not None)
    hosts = [v["id"] for v in _values(entity, ids.HOST)]
    sources = tuple({s for h in hosts for s in DBNAME_SOURCES.get(h, ())}) or ("wikimedia", "miraheze")
    for code in _values(entity, ids.DATABASE_CODE):
        wikis = set(w for w in conn.execute(select(source_listing.c.wiki_id).where(
            source_listing.c.source.in_(sources), source_listing.c.source_id == code)).scalars() if w)
        if len(wikis) == 1:  # a code shared by two farms says nothing without a host
            found.setdefault(ids.DATABASE_CODE, set()).update(wikis)
    return {p: w for p, w in found.items() if w}


def match(engine: Engine, client: LibrarybaseClient, *, dry_run: bool = False) -> MatchResult:
    result = MatchResult()
    with engine.connect() as conn:
        known = dict(conn.execute(select(lb_item.c.qid, lb_item.c.wiki_id)).all())
    linked = {w for w in known.values() if w is not None}
    found_qids: dict[str, None] = {}
    for prop in MATCH_PROPS:
        found_qids.update(dict.fromkeys(client.search(f"haswbstatement:{prop}")))
    todo = [q for q in found_qids if q not in known]
    result.already = len(found_qids) - len(todo)
    with engine.begin() as conn:
        for qid, entity in client.entities(todo):
            if entity is None or not _is_wiki(entity):
                continue
            result.items += 1
            found = candidates(conn, entity)
            wikis = set().union(*found.values()) if found else set()
            if not wikis:
                result.unmatched.append(qid)
            elif len(wikis) > 1:
                result.ambiguous.append((qid, sorted(wikis)))
            else:
                (wiki_id,) = wikis
                if wiki_id in linked:
                    result.taken.append((qid, wiki_id))
                    continue
                by = next(p for p in (ids.DOMAIN_NAME, ids.OFFICIAL_WEBSITE, ids.EXACT_MATCH, ids.DATABASE_CODE)
                          if p in found)
                result.matched[qid] = wiki_id
                result.by[by] += 1
                linked.add(wiki_id)
                if not dry_run:
                    conn.execute(insert(lb_item).values(qid=qid, wiki_id=wiki_id, matched_by=by))
    return result


# --- the "stated in" property ---

def resolve_stated_in(client: LibrarybaseClient, *, create: bool = False) -> str | None:
    """Find the "stated in" property by its English label and use it (``ids.STATED_IN``).
    With ``create``, make it if there is none (a write: log in first). None if not found."""
    if ids.stated_in_ready():
        return ids.STATED_IN
    found = client.properties_labelled(ids.STATED_IN_LABEL)
    right = [pid for pid, kind in found if kind == ids.STATED_IN_DATATYPE]
    if len(right) > 1 or (found and not right):
        raise LibrarybaseError(f"Properties labelled {ids.STATED_IN_LABEL!r}: {found}; expected one of datatype "
                               f"{ids.STATED_IN_DATATYPE}")
    if right:
        pid = right[0]
    elif create:
        pid, _, _ = client.edit_entity(None, {
            "labels": {"en": {"language": "en", "value": ids.STATED_IN_LABEL}},
            "descriptions": {"en": {"language": "en", "value": ids.STATED_IN_DESCRIPTION}},
            "datatype": ids.STATED_IN_DATATYPE,
        }, base_revision=None, summary="EveryMediaWiki: property for references", new="property")
        log.info("Created %s %r", pid, ids.STATED_IN_LABEL)
    else:
        return None
    ids.STATED_IN = pid
    return pid


# --- export ---

@dataclass
class ExportResult:
    wikis: int = 0
    created: list[tuple[int, str]] = field(default_factory=list)
    updated: int = 0
    unchanged: int = 0
    skipped_same: int = 0
    """Not read: nothing changed in the collector since the last export."""
    duplicates: list[tuple[int, list[str]]] = field(default_factory=list)
    """Wikis with more than one item: not written until the items are merged."""
    blocked: list[int] = field(default_factory=list)
    """Wikis not created because an unlinked item points at them along with other wikis."""
    match: MatchResult | None = None
    errors: list[tuple[int, str]] = field(default_factory=list)
    changes: Counter = field(default_factory=Counter)


def targets(engine: Engine, wiki_ids: Collection[int] | None, create: bool,
            also: Collection[int] = ()) -> list[int]:
    """Wikis to export: those with an item (or in ``also``), and online wikis without one
    (when creating)."""
    with engine.connect() as conn:
        if wiki_ids:
            return sorted(set(wiki_ids))
        linked = select(lb_item.c.wiki_id).where(lb_item.c.wiki_id.is_not(None))
        cond = wiki.c.id.in_(linked) | wiki.c.id.in_(list(also))
        if create:
            cond = cond | (wiki.c.status == "online")
        return list(conn.execute(select(wiki.c.id).where(cond).order_by(wiki.c.id)).scalars())


def _batches(ids_: list[int], size: int = BATCH) -> Iterator[list[int]]:
    for i in range(0, len(ids_), size):
        yield ids_[i:i + size]


def export(
    engine: Engine,
    client: LibrarybaseClient,
    *,
    wiki_ids: Collection[int] | None = None,
    limit: int | None = None,
    create: bool = True,
    dry_run: bool = False,
    force: bool = False,
    report: Callable[[int, str | None, dict | None, Edit], None] | None = None,
) -> ExportResult:
    """Write each target wiki's statements to its item (creating one for an online wiki
    without). ``limit`` counts items created or edited. With ``dry_run``, nothing is written:
    the result says what would be. ``report`` is called with (wiki id, qid or None for a new
    item, the item as read, edit) for each edit made or, in a dry run, that would be."""
    resolve_stated_in(client)
    if not dry_run and not ids.stated_in_ready():
        raise LibrarybaseError(f"No property labelled {ids.STATED_IN_LABEL!r} on Librarybase: "
                               "nothing can be written until it is created (emw librarybase stated-in --create)")
    result = ExportResult()
    claimed: set[int] = set()
    if create:
        # Link existing items first, so none gets a duplicate.
        result.match = match(engine, client, dry_run=dry_run)
        claimed = result.match.claimed
    component_map = components.load_map(engine)
    languages = client.monolingual_languages()
    todo = targets(engine, wiki_ids, create, result.match.matched.values() if dry_run and result.match else ())
    written = 0
    for batch in _batches(todo):
        if limit is not None and written >= limit:
            break
        with engine.connect() as conn:
            records = desired.load(conn, batch)
            items: dict[int, list[tuple[str, str | None]]] = {}
            for r in conn.execute(select(lb_item.c.wiki_id, lb_item.c.qid, lb_item.c.exported_hash)
                                  .where(lb_item.c.wiki_id.in_(batch))):
                items.setdefault(r.wiki_id, []).append((r.qid, r.exported_hash))
        if dry_run and result.match:  # links a real run would have made
            for qid, wid in result.match.matched.items():
                if wid in batch:
                    items.setdefault(wid, []).append((qid, None))
        wants = {rec.id: desired.build(rec, component_map, languages) for rec in records}
        to_read = {}
        for wid, want in wants.items():
            linked = items.get(wid, [])
            if len(linked) > 1:
                result.duplicates.append((wid, sorted(q for q, _ in linked)))
            elif linked:
                qid, digest = linked[0]
                if digest == want.digest() and not force:
                    result.skipped_same += 1
                else:
                    to_read[qid] = wid
        entities = dict(client.entities(to_read)) if to_read else {}
        with engine.connect() as conn:
            claims_of = owned.load(conn, to_read)

        for wid, want in wants.items():
            if limit is not None and written >= limit:
                break
            linked = items.get(wid, [])
            if len(linked) > 1:
                continue
            result.wikis += 1
            try:
                if linked:
                    qid = linked[0][0]
                    if qid not in to_read:
                        continue
                    written += _update(engine, client, result, wid, qid, want, entities.get(qid),
                                       claims_of.get(qid), dry_run, report)
                elif create and records_status(records, wid) == "online":
                    if wid in claimed:
                        result.blocked.append(wid)
                        continue
                    written += _create(engine, client, result, wid, want, dry_run, report)
            except LibrarybaseError as exc:
                log.error("Wiki %d: %s", wid, exc)
                result.errors.append((wid, str(exc)))
                if exc.code in ("uncertain", "assertuserfailed", "permissiondenied", "blocked"):
                    raise
        log.info("Librarybase export: %d wikis, %d created, %d updated so far",
                 result.wikis, len(result.created), result.updated)
    return result


def records_status(records: list[desired.WikiRecord], wiki_id: int) -> str | None:
    return next((r.status for r in records if r.id == wiki_id), None)


def _record(engine: Engine, qid: str, digest: str, revision: int | None) -> None:
    with engine.begin() as conn:
        values = {"exported_hash": digest, "exported_at": func.now()}
        if revision is not None:
            values["revision"] = revision
        conn.execute(update(lb_item).where(lb_item.c.qid == qid).values(**values))


def _owned(engine, qid: str, entity: dict, recorded: set[str] | None, dry_run: bool) -> set[str]:
    """Our claim ids on ``qid``: as recorded, or (the first time) inferred and recorded."""
    if recorded is not None:
        return recorded
    inferred = owned.infer(entity)
    if not dry_run:
        with engine.begin() as conn:
            owned.record(conn, qid, inferred, "inferred")
    return set(inferred)


def _record_written(engine, client, qid: str, before: dict | None, after: dict | None) -> None:
    """Record the claims an edit made: those on the item now that were not on it before."""
    if after is None:
        (_, entity), = client.entities([qid])
        after = (entity or {}).get("claims") or {}
    had = owned.claim_props(before)
    made = {g: p for g, p in owned.claim_props({"claims": after}).items() if g not in had}
    with engine.begin() as conn:
        owned.record(conn, qid, made, "written")


def _update(engine, client, result, wid, qid, want, entity, recorded, dry_run, report) -> int:
    if entity is None:
        result.errors.append((wid, f"{qid} does not exist on Librarybase"))
        return 0
    ours = _owned(engine, qid, entity, recorded, dry_run)
    edit = diff(want, entity, ours)
    if not edit:
        result.unchanged += 1
        if not dry_run:
            _record(engine, qid, want.digest(), None)
        return 0
    result.changes.update(edit.counts)
    if report:
        report(wid, qid, entity, edit)
    if dry_run:
        result.updated += 1
        return 1
    try:
        _, rev, after = client.edit_entity(qid, edit.data(), base_revision=entity.get("lastrevid"),
                                           summary=SUMMARY)
    except EditConflict:
        (_, entity), = client.entities([qid])
        edit = diff(want, entity, ours)
        if not edit:
            result.unchanged += 1
            _record(engine, qid, want.digest(), None)
            return 0
        _, rev, after = client.edit_entity(qid, edit.data(), base_revision=entity.get("lastrevid"),
                                           summary=SUMMARY)
    _record_written(engine, client, qid, entity, after)
    result.updated += 1
    _record(engine, qid, want.digest(), rev)
    return 1


def _create(engine, client, result, wid, want, dry_run, report) -> int:
    edit: Edit = diff(want, None)
    result.changes.update(edit.counts)
    if report:
        report(wid, None, None, edit)
    if dry_run:
        result.created.append((wid, "(new)"))
        return 1
    for attempt in (1, 2):
        since = datetime.now(UTC) - RECOVER_SLACK
        try:
            qid, rev, after = client.edit_entity(None, edit.data(), base_revision=None, summary=SUMMARY)
            break
        except LibrarybaseError as exc:
            if exc.code != "uncertain":
                raise
            found = _find_creation(engine, client, want, since)
            if found:
                qid, rev, after = found
                log.warning("Wiki %d: %s; it did save, as %s", wid, exc, qid)
                break
            if attempt == 2:
                raise
            log.warning("Wiki %d: %s; no item was made, so creating it again", wid, exc)
    with engine.begin() as conn:
        conn.execute(insert(lb_item).values(qid=qid, wiki_id=wid, matched_by="created",
                                            exported_hash=want.digest(), exported_at=func.now(), revision=rev))
    _record_written(engine, client, qid, None, after)
    result.created.append((wid, qid))
    return 1


def _find_creation(engine, client, want, since) -> tuple[str, int, dict] | None:
    """The item an uncertain create made, if it made one: an item this account created
    since the request that no wiki has yet and that names this wiki's domain, website
    or API endpoint. None once RECOVER_CHECKS looks find nothing; an error if several fit."""
    for check in range(RECOVER_CHECKS):
        if check:
            client.wait(RECOVER_WAIT)
        made = client.creations_since(since)
        if not made:
            continue
        with engine.connect() as conn:
            known = set(conn.execute(select(lb_item.c.qid).where(lb_item.c.qid.in_(made))).scalars())
        fits = [(q, e) for q, e in client.entities(q for q in made if q not in known)
                if e is not None and _same_wiki(e, want)]
        if len(fits) > 1:
            raise LibrarybaseError(f"An uncertain create left several items for one wiki: "
                                   f"{', '.join(q for q, _ in fits)}", "uncertain")
        if fits:
            qid, entity = fits[0]
            return qid, int(entity["lastrevid"]), entity.get("claims") or {}
    return None


def _same_wiki(entity: dict, want: desired.WikiExport) -> bool:
    ours = {(s.prop, s.key) for s in want.statements if s.prop in SAME_WIKI_PROPS}
    theirs = {(p, value_key(claim_value(c))) for p in SAME_WIKI_PROPS
              for c in entity.get("claims", {}).get(p, [])}
    return bool(ours & theirs)
