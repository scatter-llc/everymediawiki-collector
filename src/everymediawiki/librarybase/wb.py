"""Wikibase JSON: values, snaks, statements and references, and how two values compare.

Everything here works on the JSON that ``wbgetentities`` returns and
``wbeditentity`` accepts, so an existing statement can be changed by editing
its JSON and sending it back with its id.
"""

from __future__ import annotations

import copy
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from . import ids

DataValue = dict[str, Any]
Claim = dict[str, Any]
Snaks = tuple[tuple[str, DataValue], ...]


# --- values ---

_SPACE = re.compile(r"\s+")


def clean(value: str) -> str:
    """Wikibase refuses strings with tabs, line breaks or edge whitespace: fold every run into one space."""
    return _SPACE.sub(" ", value).strip()

def item(qid: str) -> DataValue:
    return {"type": "wikibase-entityid", "value": {"entity-type": "item", "numeric-id": int(qid[1:]), "id": qid}}


def string(value: str) -> DataValue:
    """A string, external-id or URL value: all three are strings in JSON."""
    return {"type": "string", "value": clean(value)}


def text(value: str, language: str) -> DataValue:
    return {"type": "monolingualtext", "value": {"text": clean(value), "language": language}}


def day(when: datetime) -> DataValue:
    """A date, to the day (UTC)."""
    return {"type": "time", "value": {
        "time": when.strftime("+%Y-%m-%dT00:00:00Z"), "timezone": 0, "before": 0, "after": 0,
        "precision": 11, "calendarmodel": ids.GREGORIAN,
    }}


def value_key(dv: DataValue | None) -> Any:
    """What makes two values the same.

    URLs compare without their scheme and trailing slash, so an existing
    ``http://www.wikidata.org/entity/Q1`` matches ``https://www.wikidata.org/entity/Q1``.

    >>> value_key(string("https://x.org/")) == value_key(string("http://x.org"))
    True
    >>> value_key(string("https://WWW.Wikidata.org/entity/Q5"))
    'www.wikidata.org/entity/Q5'
    >>> value_key(item("Q5"))
    'Q5'
    """
    if dv is None:
        return None
    v = dv["value"]
    kind = dv["type"]
    if kind == "wikibase-entityid":
        return v.get("id") or f"Q{v['numeric-id']}"
    if kind == "string":
        s = v.strip()
        for scheme in ("https://", "http://", "//"):
            if s[:len(scheme)].lower() == scheme:
                host, slash, path = s[len(scheme):].partition("/")
                return (host.lower() + slash + path).rstrip("/")
        return s
    if kind == "monolingualtext":
        return (v["text"], v["language"])
    if kind == "time":
        return (v["time"], v["precision"])
    return repr(v)


# --- snaks, references, claims ---

def snak(prop: str, dv: DataValue) -> dict[str, Any]:
    return {"snaktype": "value", "property": prop, "datavalue": dv}


def snak_group(snaks: Snaks) -> tuple[dict[str, list], list[str]]:
    grouped: dict[str, list] = {}
    for prop, dv in snaks:
        grouped.setdefault(prop, []).append(snak(prop, dv))
    return grouped, list(grouped)


def reference(stated_in: str | None, url: str | None, retrieved: datetime | None) -> Snaks:
    """A reference: stated in ``stated_in`` (an item), at ``url``, retrieved on that day."""
    snaks: list[tuple[str, DataValue]] = []
    if stated_in is not None:
        snaks.append((ids.STATED_IN, item(stated_in)))
    if url is not None:
        snaks.append((ids.REFERENCE_URL, string(url)))
    if retrieved is not None:
        snaks.append((ids.RETRIEVED, day(retrieved)))
    return tuple(snaks)


@dataclass
class Statement:
    """A statement we want on an item."""

    prop: str
    value: DataValue
    qualifiers: Snaks = ()
    references: tuple[Snaks, ...] = ()

    @property
    def key(self) -> Any:
        return value_key(self.value)

    def claim(self) -> Claim:
        """The JSON for a new statement."""
        c: Claim = {"type": "statement", "rank": "normal", "mainsnak": snak(self.prop, self.value)}
        if self.qualifiers:
            c["qualifiers"], c["qualifiers-order"] = snak_group(self.qualifiers)
        if self.references:
            c["references"] = [dict(zip(("snaks", "snaks-order"), snak_group(r), strict=True))
                               for r in self.references]
        return c

    def signature(self) -> list:
        """What the hash of an export covers: the value and qualifiers, not the references,
        whose retrieved dates move on every check."""
        return [self.prop, value_key(self.value), sorted((p, value_key(v)) for p, v in self.qualifiers)]


@dataclass
class ComponentUse:
    """An extension or skin a wiki uses (``ended`` None) or used until ``ended``."""

    prop: str
    qid: str
    version: str | None
    ended: datetime | None = None
    references: tuple[Snaks, ...] = field(default=())

    def statement(self) -> Statement:
        quals: Snaks = ((ids.SOFTWARE_VERSION, string(self.version)),) if self.version else ()
        return Statement(self.prop, item(self.qid), quals, self.references)

    def signature(self) -> list:
        return [self.prop, self.qid, self.version, self.ended.date().isoformat() if self.ended else None]


# --- reading existing claims ---

def claim_value(claim: Claim) -> DataValue | None:
    return claim.get("mainsnak", {}).get("datavalue")


def qualifier_values(claim: Claim, prop: str) -> list[DataValue]:
    return [s["datavalue"] for s in claim.get("qualifiers", {}).get(prop, []) if "datavalue" in s]


def legacy_dataset(ref: dict) -> str | None:
    """The dataset a reference written before 2026-12-14 cites: one stated in dataset
    (P22) snak naming one of the exporter's datasets, at most a retrieved date (P65)
    beside it, and nothing else. None for any other reference."""
    snaks = ref.get("snaks", {})
    if set(snaks) - {ids.STATED_IN_DATASET, ids.RETRIEVED}:
        return None
    cited = snaks.get(ids.STATED_IN_DATASET, [])
    if len(cited) != 1 or "datavalue" not in cited[0] or len(snaks.get(ids.RETRIEVED, [])) > 1:
        return None
    qid = value_key(cited[0]["datavalue"])
    return qid if qid in ids.LEGACY_DATASETS else None


def written_by_exporter(claim: Claim) -> bool:
    """Whether a claim on an item read before claim ids were recorded was written by the
    exporter: one of its references has the exporter's old shape. Only a dataset item
    created for the exporter counts on its own; Wikidata (Q2) is cited by others too, so
    a Q2 reference counts only beside a retrieved date and nothing else, the way the
    exporter wrote it."""
    for ref in claim.get("references", []):
        ds = legacy_dataset(ref)
        if ds is not None and (ds != ids.WIKIDATA or ids.RETRIEVED in ref.get("snaks", {})):
            return True
    return False


def legacy_retrieved(ref: dict) -> DataValue | None:
    found = ref.get("snaks", {}).get(ids.RETRIEVED, [])
    return found[0].get("datavalue") if found else None


def recited(claim: Claim, citation: Callable[[dict], Snaks | None]) -> Claim | None:
    """``claim`` with each old-style reference replaced by ``citation(ref)`` (keeping its
    retrieved date), or None if it has none to replace. Other references, and old ones
    with no citation, are kept as they are."""
    refs = claim.get("references", [])
    new_refs, changed = [], False
    for ref in refs:
        cite = citation(ref) if legacy_dataset(ref) else None
        if not cite:
            new_refs.append(ref)
            continue
        snaks = list(cite)
        if (when := legacy_retrieved(ref)) is not None:
            snaks.append((ids.RETRIEVED, when))
        grouped, order = snak_group(tuple(snaks))
        new = {"snaks": grouped, "snaks-order": order}
        if new not in new_refs:
            new_refs.append(new)
        changed = True
    if not changed:
        return None
    out = copy.deepcopy(claim)
    out["references"] = new_refs
    return out


def with_value(claim: Claim, stmt: Statement) -> Claim:
    """``claim`` changed to ``stmt``'s value, qualifiers and references; its id is kept."""
    new = stmt.claim()
    new["id"] = claim["id"]
    new["rank"] = claim.get("rank", "normal")
    return new


def with_qualifier(claim: Claim, prop: str, dv: DataValue, replace: bool = False) -> Claim:
    """``claim`` with qualifier ``prop`` = ``dv`` added (or, with ``replace``, set to it)."""
    new = copy.deepcopy(claim)
    quals = new.setdefault("qualifiers", {})
    if replace or prop not in quals:
        quals[prop] = []
    quals[prop].append(snak(prop, dv))
    order = new.setdefault("qualifiers-order", [])
    if prop not in order:
        order.append(prop)
    return new
