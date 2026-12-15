"""Which statements on Librarybase the exporter wrote, by claim id.

The exporter changes only its own statements. Each edit's new claim ids are
recorded in ``lb_claim``. An item exported before ids were recorded has its
statements inferred once, from the reference shape the exporter used then
(:func:`.wb.written_by_exporter`), and is marked as recorded.
"""

from __future__ import annotations

from collections.abc import Collection, Mapping

from sqlalchemy import Connection, func, select, update
from sqlalchemy.dialects.postgresql import insert

from ..schema import lb_claim, lb_item
from .wb import written_by_exporter


def claim_props(entity: Mapping | None) -> dict[str, str]:
    """Claim id -> property, for every statement on ``entity``."""
    return {c["id"]: prop for prop, cs in ((entity or {}).get("claims") or {}).items() for c in cs if "id" in c}


def load(conn: Connection, qids: Collection[str]) -> dict[str, set[str] | None]:
    """The exporter's claim ids on each item; None for one whose claims are not recorded yet."""
    qids = list(qids)
    if not qids:
        return {}
    out: dict[str, set[str] | None] = {
        r.qid: (set() if r.claims_recorded_at is not None else None)
        for r in conn.execute(select(lb_item.c.qid, lb_item.c.claims_recorded_at).where(lb_item.c.qid.in_(qids)))
    }
    for qid, guid in conn.execute(select(lb_claim.c.qid, lb_claim.c.guid).where(lb_claim.c.qid.in_(qids))):
        if out.get(qid) is not None:
            out[qid].add(guid)
    return out


def infer(entity: Mapping) -> dict[str, str]:
    """Claim id -> property for the statements on ``entity`` the exporter wrote before ids
    were recorded."""
    return {c["id"]: prop for prop, cs in (entity.get("claims") or {}).items()
            for c in cs if "id" in c and written_by_exporter(c)}


def record(conn: Connection, qid: str, claims: Mapping[str, str], how: str) -> None:
    """Record ``claims`` (id -> property) on ``qid`` as the exporter's, and mark the item recorded."""
    if claims:
        conn.execute(insert(lb_claim).on_conflict_do_nothing(index_elements=["guid"]),
                     [{"guid": g, "qid": qid, "property": p, "recorded_by": how} for g, p in claims.items()])
    conn.execute(update(lb_item).where(lb_item.c.qid == qid, lb_item.c.claims_recorded_at.is_(None))
                 .values(claims_recorded_at=func.now()))
