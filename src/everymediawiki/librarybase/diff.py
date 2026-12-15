"""Compare what an item should say with what it says, and build the edit.

The rules keep the export additive:

* nothing is ever removed;
* a statement is changed only if the exporter wrote it: its id is in ``owned``
  (see :mod:`.owned`); others are left as they are;
* references are written with a statement and not refreshed afterwards, so an
  unchanged wiki causes no edit. The one exception: a reference of ours in the
  shape written before 2026-12-14 (stated in dataset, P22) is replaced once by
  one naming the specific source and record, keeping its retrieved date.

Per property:

* **once** (P19, P34, P35, P37, P41): added only if the item has no statement for it;
* **each value** (P24, P72): every value not already there is added;
* **one per Wikibase** (P1): a link is added unless the item already links to an
  entity on that Wikibase (Wikidata, Wikibase World, Miraheze Communities);
* **latest** (P73, P75): one current value; ours is replaced when it changes;
* **status** (P74): a period with a start time. When the status changes, our
  current period gets an end time and a new one starts. ``unreachable`` is
  never written: it is usually a passing failure, and the collector marks a
  wiki defunct after enough of them;
* **components** (P76, P78): one statement per extension or skin with its
  version (P77). A version change updates ours; one no longer in use gets an
  end time.
"""

from __future__ import annotations

from collections.abc import Collection
from dataclasses import dataclass, field
from typing import Any

from . import ids
from .desired import WikiExport
from .wb import (
    Claim, ComponentUse, Statement, claim_value, day, legacy_dataset, qualifier_values, recited, string,
    value_key, with_qualifier, with_value,
)

ONCE = frozenset({ids.ITEM_TYPE, ids.DATABASE_CODE, ids.TITLE, ids.HOST, ids.OFFICIAL_WEBSITE})
EACH_VALUE = frozenset({ids.INTERNET_ARCHIVE_ID, ids.DOMAIN_NAME})
LATEST = frozenset({ids.API_ENDPOINT, ids.MEDIAWIKI_VERSION})
NOT_WRITTEN_STATUSES = frozenset({ids.STATUS_ITEMS["unreachable"]})


@dataclass
class Edit:
    """The changes for one item: ``claims`` to send (with ``id`` when changing one)."""

    claims: list[Claim] = field(default_factory=list)
    labels: dict[str, str] = field(default_factory=dict)
    descriptions: dict[str, str] = field(default_factory=dict)
    counts: dict[str, int] = field(default_factory=dict)
    """What changed, e.g. ``{"add P72": 2, "end P76": 1}``."""

    def __bool__(self) -> bool:
        return bool(self.claims or self.labels or self.descriptions)

    def note(self, what: str, prop: str) -> None:
        key = f"{what} {prop}"
        self.counts[key] = self.counts.get(key, 0) + 1

    def added(self, prop: str) -> list[Claim]:
        return [c for c in self.claims if "id" not in c and c["mainsnak"]["property"] == prop]

    def data(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        if self.labels:
            out["labels"] = {k: {"language": k, "value": v} for k, v in self.labels.items()}
        if self.descriptions:
            out["descriptions"] = {k: {"language": k, "value": v} for k, v in self.descriptions.items()}
        if self.claims:
            out["claims"] = self.claims
        return out


def diff(want: WikiExport, entity: dict | None, owned: Collection[str] = frozenset()) -> Edit:
    """The edit that brings ``entity`` (None for a new item) up to ``want``. ``owned`` are
    the ids of the statements on it the exporter wrote."""
    entity = entity or {}
    claims: dict[str, list[Claim]] = entity.get("claims") or {}
    edit = Edit()

    def is_ours(claim: Claim) -> bool:
        return claim.get("id") in owned

    if "en" not in (entity.get("labels") or {}) and want.label:
        edit.labels["en"] = want.label
    if "en" not in (entity.get("descriptions") or {}):
        edit.descriptions["en"] = want.description

    for stmt in want.statements:
        have = claims.get(stmt.prop, [])
        if stmt.prop in ONCE:
            if not have:
                _add(edit, stmt)
        elif stmt.prop == ids.EXACT_MATCH:
            # One entity per Wikibase: an item already linked to Wikidata keeps its link.
            base = _wikibase(stmt.key)
            if all(_wikibase(value_key(claim_value(c))) != base for c in have + edit.added(stmt.prop)):
                _add(edit, stmt)
        elif stmt.prop in EACH_VALUE:
            if all(value_key(claim_value(c)) != stmt.key for c in have):
                _add(edit, stmt)
        elif stmt.prop in LATEST:
            _latest(edit, stmt, have, is_ours)
        elif stmt.prop == ids.AVAILABILITY:
            _status(edit, stmt, have, is_ours)
        else:
            raise ValueError(f"no rule for {stmt.prop}")

    for prop in (ids.USES_EXTENSION, ids.USES_SKIN):
        _components(edit, [u for u in want.uses if u.prop == prop], claims.get(prop, []), is_ours)
    _recite(edit, want, claims, is_ours)
    return edit


def _recite(edit: Edit, want: WikiExport, claims: dict[str, list[Claim]], is_ours) -> None:
    """Replace the old-style references on our statements, in the changes already made
    to them and on the statements not otherwise changed."""
    def cite(claim: Claim) -> Claim | None:
        prop, key = claim["mainsnak"]["property"], value_key(claim_value(claim))

        def citation(ref: dict):
            ds = legacy_dataset(ref)
            source = ids.LEGACY_SOURCES.get(ds) if ds else None
            return want.citation(source, prop, key) if source else None
        return recited(claim, citation)

    changing = {c["id"]: n for n, c in enumerate(edit.claims) if "id" in c}
    for prop, have in claims.items():
        for c in have:
            if not is_ours(c):
                continue
            n = changing.get(c["id"])
            new = cite(edit.claims[n] if n is not None else c)
            if new is None:
                continue
            if n is not None:
                edit.claims[n] = new
            else:
                edit.claims.append(new)
            edit.note("cite", prop)


def _wikibase(key: Any) -> Any:
    """``www.wikidata.org`` for ``www.wikidata.org/entity/Q1``."""
    return key.split("/", 1)[0] if isinstance(key, str) else key


def _add(edit: Edit, stmt: Statement) -> None:
    edit.claims.append(stmt.claim())
    edit.note("add", stmt.prop)


def _latest(edit: Edit, stmt: Statement, have: list[Claim], is_ours) -> None:
    if any(value_key(claim_value(c)) == stmt.key for c in have):
        return
    ours = [c for c in have if is_ours(c)]
    if ours:
        edit.claims.append(with_value(ours[0], stmt))
        edit.note("update", stmt.prop)
    elif not have:
        _add(edit, stmt)
    # else: someone else's value differs; leave it.


def _open(claim: Claim) -> bool:
    return not qualifier_values(claim, ids.END_TIME)


def _status(edit: Edit, stmt: Statement, have: list[Claim], is_ours) -> None:
    if stmt.key in NOT_WRITTEN_STATUSES:
        return
    current = [c for c in have if _open(c)]
    if any(value_key(claim_value(c)) == stmt.key for c in current):
        return
    start = dict(stmt.qualifiers).get(ids.START_TIME)
    for c in current:
        if is_ours(c) and start is not None:
            edit.claims.append(with_qualifier(c, ids.END_TIME, start))
            edit.note("end", stmt.prop)
    _add(edit, stmt)


def _components(edit: Edit, uses: list[ComponentUse], have: list[Claim], is_ours) -> None:
    by_item: dict[Any, list[Claim]] = {}
    for c in have:
        by_item.setdefault(value_key(claim_value(c)), []).append(c)
    for use in uses:
        claims = [c for c in by_item.get(use.qid, []) if _open(c)]
        if use.ended is not None:
            for c in claims:
                if is_ours(c):
                    edit.claims.append(with_qualifier(c, ids.END_TIME, day(use.ended)))
                    edit.note("end", use.prop)
            continue
        if not claims:
            _add(edit, use.statement())
            continue
        c = claims[0]
        versions = [value_key(v) for v in qualifier_values(c, ids.SOFTWARE_VERSION)]
        if use.version and versions != [value_key(string(use.version))] and is_ours(c):
            edit.claims.append(with_qualifier(c, ids.SOFTWARE_VERSION, string(use.version), replace=True))
            edit.note("update", use.prop)
