"""Compare what a World News entity should say with what its item says, and build the edit.

Additive, like the EveryMediaWiki exporter: nothing is ever removed, and a
statement is changed only if the World News exporter wrote it (its claim id is
in ``news_lb_claim``). Per property:

* **once** (P19, P35): added only if the item has no statement for it;
* **one link per Wikibase** (P1): added unless the item already links to Wikidata;
* **each value** (P72, P41, P61, classified as, published by, place served, feed
  URL, news sitemap URL): every value not already there is added;
* **latest** (P49 language code, redirects to): one current value; ours is
  replaced when it changes, someone else's is left;
* **status** (P74): a period with a start time; when it changes, our open period
  gets an end time and a new one starts.
"""

from __future__ import annotations

from collections.abc import Callable, Collection
from typing import Any

from ..librarybase import ids
from ..librarybase.diff import Edit
from ..librarybase.wb import Claim, Statement, claim_value, qualifier_values, value_key, with_qualifier, with_value

ONCE = frozenset({ids.ITEM_TYPE, ids.TITLE})


def diff(statements: list[Statement], label: str | None, description: str, entity: dict | None,
         is_ours: Callable[[Claim], bool], latest: Collection[str]) -> Edit:
    """The edit bringing ``entity`` (None for a new item) up to ``statements``.
    ``latest`` names the properties that hold one current value."""
    entity = entity or {}
    claims: dict[str, list[Claim]] = entity.get("claims") or {}
    edit = Edit()
    if label and "en" not in (entity.get("labels") or {}):
        edit.labels["en"] = label
    if description and "en" not in (entity.get("descriptions") or {}):
        edit.descriptions["en"] = description

    for stmt in statements:
        have = claims.get(stmt.prop, []) + edit.added(stmt.prop)
        if stmt.prop in ONCE:
            if not have:
                _add(edit, stmt)
        elif stmt.prop == ids.EXACT_MATCH:
            base = _wikibase(stmt.key)
            if all(_wikibase(value_key(claim_value(c))) != base for c in have):
                _add(edit, stmt)
        elif stmt.prop == ids.AVAILABILITY:
            _status(edit, stmt, claims.get(stmt.prop, []), is_ours)
        elif stmt.prop in latest:
            _latest(edit, stmt, claims.get(stmt.prop, []), is_ours)
        elif all(value_key(claim_value(c)) != stmt.key for c in have):
            _add(edit, stmt)
    return edit


def _wikibase(key: Any) -> Any:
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


def _status(edit: Edit, stmt: Statement, have: list[Claim], is_ours) -> None:
    current = [c for c in have if not qualifier_values(c, ids.END_TIME)]
    start = dict(stmt.qualifiers).get(ids.START_TIME)
    for c in current:
        if is_ours(c) and start is not None and value_key(claim_value(c)) != stmt.key:
            edit.claims.append(with_qualifier(c, ids.END_TIME, start))
            edit.note("end", stmt.prop)
    if all(value_key(claim_value(c)) != stmt.key for c in current):
        _add(edit, stmt)  # someone else's open statement with this value is enough
