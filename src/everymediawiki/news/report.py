"""The per-source report: how much each source contributes, and how often it is right.

For each source: listings, listings with a usable domain, websites, websites
checked, the share that answered, the share corroborated by another source,
and the share promoted. Plus the overlap between every pair of sources, check
outcomes, and Wikidata match decisions. These are measurements for deciding
which sources to treat as seeds; none of them becomes a statement on an item.
"""

from __future__ import annotations

from typing import Any

from sqlalchemy import Engine, text


def build(engine: Engine) -> dict[str, Any]:
    with engine.connect() as conn:
        sources = [dict(r._mapping) for r in conn.execute(text("""
            WITH per AS (
                SELECT l.source, l.site_id, s.status, s.last_checked_at, s.promoted_at,
                       EXISTS (SELECT 1 FROM news_listing o
                               WHERE o.site_id = l.site_id AND o.source <> l.source) AS corroborated
                FROM news_listing l LEFT JOIN news_site s ON s.id = l.site_id
            )
            SELECT source,
                   count(*) AS listings,
                   count(site_id) AS located,
                   count(DISTINCT site_id) AS sites,
                   count(DISTINCT site_id) FILTER (WHERE last_checked_at IS NOT NULL) AS checked,
                   count(DISTINCT site_id) FILTER (WHERE status = 'online') AS answered,
                   count(DISTINCT site_id) FILTER (WHERE corroborated) AS corroborated,
                   count(DISTINCT site_id) FILTER (WHERE promoted_at IS NOT NULL) AS promoted
            FROM per GROUP BY source ORDER BY source
        """))]
        for s in sources:
            s["answered_share"] = round(s["answered"] / s["checked"], 3) if s["checked"] else None
            s["corroborated_share"] = round(s["corroborated"] / s["sites"], 3) if s["sites"] else None
        overlap = [dict(r._mapping) for r in conn.execute(text("""
            SELECT a.source AS a, b.source AS b, count(DISTINCT a.site_id) AS sites
            FROM news_listing a JOIN news_listing b ON a.site_id = b.site_id AND a.source < b.source
            GROUP BY a.source, b.source ORDER BY a.source, b.source
        """))]
        statuses = dict(conn.execute(text("SELECT status, count(*) FROM news_site GROUP BY status")).all())
        promoted = dict(conn.execute(text("""
            SELECT split_part(promotion_reason, ':', 1), count(*) FROM news_site
            WHERE promoted_at IS NOT NULL GROUP BY 1
        """)).all())
        outcomes = dict(conn.execute(text("""
            SELECT outcome || coalesce(':' || error_class, ''), count(*) FROM (
                SELECT DISTINCT ON (site_id) outcome, error_class FROM news_check_log
                ORDER BY site_id, checked_at DESC
            ) last GROUP BY 1 ORDER BY 2 DESC
        """)).all())
        walls = dict(conn.execute(text("""
            SELECT detail, count(*) FROM (
                SELECT DISTINCT ON (site_id) outcome, detail FROM news_check_log
                ORDER BY site_id, checked_at DESC
            ) last WHERE outcome = 'blocked' GROUP BY 1 ORDER BY 2 DESC
        """)).all())
        observed = dict(conn.execute(text("""
            SELECT key, count(*) FROM news_observation WHERE valid_to IS NULL GROUP BY key ORDER BY key
        """)).all())
        redirected = conn.execute(text("""
            SELECT count(*) FROM news_observation o JOIN news_site s ON s.id = o.site_id
            WHERE o.key = 'final_host' AND o.valid_to IS NULL AND o.value #>> '{}' <> s.domain_key
        """)).scalar_one()
        matches = [dict(r._mapping) for r in conn.execute(text("""
            SELECT role, decision, count(*) AS sites FROM news_wd_match GROUP BY role, decision ORDER BY role, decision
        """))]
        places = dict(conn.execute(text("""
            SELECT scheme || ':' || CASE WHEN qid IS NULL THEN 'unresolved' ELSE 'resolved' END, count(*)
            FROM news_place GROUP BY 1
        """)).all())
    return {"sources": sources, "overlap": overlap, "site_status": statuses, "promoted": promoted,
            "last_outcomes": outcomes, "bot_walls": walls, "observations": observed,
            "redirected_to_other_host": redirected, "wikidata_matches": matches, "places": places}


def render(data: dict[str, Any]) -> str:
    lines = ["World News: sources", ""]
    head = f"{'source':<16}{'listings':>10}{'sites':>9}{'checked':>9}{'answered':>10}{'share':>7}"\
           f"{'corrob.':>9}{'share':>7}{'promoted':>10}"
    lines.append(head)
    for s in data["sources"]:
        a = f"{s['answered_share']:.0%}" if s["answered_share"] is not None else "-"
        c = f"{s['corroborated_share']:.0%}" if s["corroborated_share"] is not None else "-"
        lines.append(f"{s['source']:<16}{s['listings']:>10}{s['sites']:>9}{s['checked']:>9}{s['answered']:>10}"
                     f"{a:>7}{s['corroborated']:>9}{c:>7}{s['promoted']:>10}")
    if data["overlap"]:
        lines += ["", "Overlap (websites listed by both):"]
        lines += [f"  {o['a']} & {o['b']}: {o['sites']}" for o in data["overlap"]]

    def block(title: str, mapping: dict) -> None:
        if mapping:
            lines.extend(["", title])
            lines.extend(f"  {k}: {v}" for k, v in mapping.items())

    block("Websites by status:", data["site_status"])
    block("Promoted, by reason:", data["promoted"])
    block("Last check outcome:", data["last_outcomes"])
    block("Bot walls and refusals (counted as answering):", data["bot_walls"])
    block("Current observations:", {**data["observations"],
                                    "final host differs (redirect)": data["redirected_to_other_host"]})
    block("Wikidata matches:", {f"{m['role']} {m['decision']}": m["sites"] for m in data["wikidata_matches"]})
    block("Place codes:", data["places"])
    return "\n".join(lines)
