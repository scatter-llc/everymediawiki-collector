"""Operational report: what the registry holds and how recent runs went.

``build_report`` returns plain data (JSON-ready); ``format_report`` renders it
as text for ``emw report``. Every query is read-only.
"""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import Engine, text

STATUSES = ("candidate", "online", "private", "unreachable", "defunct", "excluded")


def parse_since(value: str, now: datetime | None = None) -> datetime:
    """Parse ``7d``, ``12h``, ``30m``, ``2w`` or an ISO date/time (UTC if naive).

    >>> now = datetime(2026, 12, 8, tzinfo=UTC)
    >>> parse_since("7d", now).isoformat()
    '2026-12-01T00:00:00+00:00'
    >>> parse_since("2026-11-30", now).isoformat()
    '2026-11-30T00:00:00+00:00'
    """
    now = now or datetime.now(UTC)
    m = re.fullmatch(r"\s*(\d+(?:\.\d+)?)\s*([mhdw])\s*", value)
    if m:
        unit = {"m": "minutes", "h": "hours", "d": "days", "w": "weeks"}[m[2]]
        return now - timedelta(**{unit: float(m[1])})
    try:
        t = datetime.fromisoformat(value.strip())
    except ValueError:
        raise ValueError(f"--since: expected e.g. 7d, 12h, 2w or an ISO date, got {value!r}") from None
    return t if t.tzinfo else t.replace(tzinfo=UTC)


def _rows(conn, sql: str, **params) -> list[dict[str, Any]]:
    return [dict(r._mapping) for r in conn.execute(text(sql), params)]


def build_report(engine: Engine, since: datetime, *, now: datetime | None = None, limit: int = 20) -> dict[str, Any]:
    """Collect the report's figures. ``since`` bounds the "recent" sections."""
    with engine.connect() as conn:
        now = now or conn.execute(text("SELECT now()")).scalar_one()
        status = {s: 0 for s in STATUSES}
        for r in _rows(conn, "SELECT status, count(*) AS n FROM wiki GROUP BY status"):
            status[r["status"]] = r["n"]

        sources = _rows(conn, """
            SELECT l.source,
                   count(*)                                   AS listings,
                   count(*) FILTER (WHERE l.domain_key IS NULL) AS unlocated,
                   count(*) FILTER (WHERE l.domain_key IS NOT NULL AND l.wiki_id IS NULL) AS unlinked,
                   count(DISTINCT l.wiki_id)                  AS wikis,
                   count(DISTINCT l.wiki_id) FILTER (WHERE w.status = 'online')  AS online,
                   count(DISTINCT l.wiki_id) FILTER (WHERE w.status = 'private') AS private,
                   count(DISTINCT l.wiki_id) FILTER (WHERE w.status = 'defunct') AS defunct,
                   max(l.last_seen)                           AS last_seen
            FROM source_listing l LEFT JOIN wiki w ON w.id = l.wiki_id
            GROUP BY l.source ORDER BY l.source
        """)
        syncs = _rows(conn, """
            SELECT DISTINCT ON (source) source, status, origin, started_at, finished_at,
                   pages, listings, unlocated, error
            FROM source_sync ORDER BY source, started_at DESC
        """)
        last_done = {r["source"]: r["finished_at"] for r in _rows(conn, """
            SELECT source, max(finished_at) AS finished_at FROM source_sync
            WHERE status = 'done' GROUP BY source
        """)}
        for s in syncs:
            s["last_done_at"] = last_done.get(s["source"])

        # How many wikis each number of sources lists, and which pairs overlap.
        listed_by = _rows(conn, """
            SELECT n_sources, count(*) AS wikis FROM (
                SELECT wiki_id, count(DISTINCT source) AS n_sources
                FROM source_listing WHERE wiki_id IS NOT NULL GROUP BY wiki_id
            ) t GROUP BY n_sources ORDER BY n_sources
        """)
        overlap = _rows(conn, """
            SELECT a.source AS a, b.source AS b, count(DISTINCT a.wiki_id) AS wikis
            FROM source_listing a
            JOIN source_listing b ON b.wiki_id = a.wiki_id AND b.source > a.source
            WHERE a.wiki_id IS NOT NULL
            GROUP BY a.source, b.source ORDER BY wikis DESC, a, b
        """)
        only_in = {r["source"]: r["wikis"] for r in _rows(conn, """
            SELECT min(source) AS source, count(*) AS wikis FROM (
                SELECT wiki_id, min(source) AS source FROM source_listing
                WHERE wiki_id IS NOT NULL GROUP BY wiki_id HAVING count(DISTINCT source) = 1
            ) t GROUP BY source
        """)}
        for s in sources:
            s["only_here"] = only_in.get(s["source"], 0)

        conflicts_open = conn.execute(text(
            "SELECT count(*) FROM merge_conflict WHERE resolved_at IS NULL")).scalar_one()
        conflicts = _rows(conn, """
            SELECT domain_key, path, wiki_ids, sources, detected_at FROM merge_conflict
            WHERE resolved_at IS NULL ORDER BY detected_at DESC LIMIT :limit
        """, limit=limit)

        checks = _rows(conn, """
            SELECT outcome, count(*) AS n, count(DISTINCT wiki_id) AS wikis,
                   percentile_cont(0.5) WITHIN GROUP (ORDER BY duration_ms) AS median_ms
            FROM check_log WHERE checked_at > :since GROUP BY outcome ORDER BY n DESC
        """, since=since)
        errors = _rows(conn, """
            SELECT coalesce(error_class, 'unknown') AS error, count(*) AS n
            FROM check_log WHERE checked_at > :since AND outcome = 'failed'
            GROUP BY 1 ORDER BY n DESC, 1 LIMIT :limit
        """, since=since, limit=limit)

        def changed_to(state: str) -> list[dict[str, Any]]:
            return _rows(conn, """
                SELECT id, site_name, api_url, status_reason, status_changed_at FROM wiki
                WHERE status = :state AND status_changed_at > :since
                ORDER BY status_changed_at DESC, id LIMIT :limit
            """, state=state, since=since, limit=limit)

        recent_counts = {r["status"]: r["n"] for r in _rows(conn, """
            SELECT status, count(*) AS n FROM wiki WHERE status_changed_at > :since GROUP BY status
        """, since=since)}
        backlog = _rows(conn, """
            SELECT count(*) FILTER (WHERE next_check_at IS NULL OR next_check_at <= :now)  AS due,
                   count(*) FILTER (WHERE next_check_at <= :now - interval '1 day')        AS overdue_day,
                   count(*) FILTER (WHERE next_check_at <= :now - interval '7 days')       AS overdue_week,
                   count(*) FILTER (WHERE lease_expires_at > :now)                         AS leased,
                   count(*) FILTER (WHERE last_checked_at IS NULL)                         AS never_checked,
                   min(next_check_at)                                                      AS oldest_due
            FROM wiki WHERE status <> 'excluded'
        """, now=now)[0]
        changed = conn.execute(text("SELECT count(*) FROM wikis_changed_since(:since)"),
                               {"since": since}).scalar_one()
        versions = _rows(conn, """
            SELECT coalesce(substring(f.value #>> '{}' FROM '^[0-9]+\\.[0-9]+'), 'other') AS version,
                   count(*) AS wikis
            FROM wiki_fact f JOIN wiki w ON w.id = f.wiki_id
            WHERE f.key = 'mw_version' AND f.valid_to IS NULL AND w.status = 'online'
            GROUP BY 1 ORDER BY wikis DESC, 1 LIMIT :limit
        """, limit=limit)
        newly_defunct, newly_online = changed_to("defunct"), changed_to("online")

    return {
        "generated_at": now,
        "since": since,
        "wikis": {"total": sum(status.values()), "by_status": status},
        "sources": sources,
        "syncs": syncs,
        "listed_by": listed_by,
        "overlap": overlap,
        "conflicts": {"open": conflicts_open, "latest": conflicts},
        "checks": {"by_outcome": checks, "errors": errors, "backlog": backlog},
        "changes": {
            "status_changes": recent_counts,
            "newly_defunct": newly_defunct,
            "newly_online": newly_online,
            "wikis_changed": changed,
        },
        "mw_versions": versions,
    }


def _t(value: datetime | None) -> str:
    return value.astimezone(UTC).strftime("%Y-%m-%d %H:%M UTC") if value else "never"


def _table(rows: list[list[Any]], header: list[str]) -> list[str]:
    cells = [header] + [["" if c is None else str(c) for c in r] for r in rows]
    widths = [max(len(r[i]) for r in cells) for i in range(len(header))]
    right = [all(re.fullmatch(r"-?[\d.]*", r[i]) for r in cells[1:]) for i in range(len(header))]
    return ["  " + "  ".join(c.rjust(w) if right[i] else c.ljust(w)
                             for i, (c, w) in enumerate(zip(r, widths))).rstrip()
            for r in cells]


def format_report(r: dict[str, Any]) -> str:
    out: list[str] = [f"EveryMediaWiki report, {_t(r['generated_at'])}; recent = since {_t(r['since'])}", ""]
    w = r["wikis"]
    out.append(f"Wikis: {w['total']}  " + ", ".join(f"{s} {n}" for s, n in w["by_status"].items()))

    out += ["", "Sources"]
    out += _table([[s["source"], s["listings"], s["wikis"], s["only_here"], s["online"], s["private"], s["defunct"],
                    s["unlocated"], s["unlinked"]] for s in r["sources"]],
                  ["source", "listings", "wikis", "only here", "online", "private", "defunct", "no location", "unlinked"])
    if r["listed_by"]:
        out.append("  wikis listed by " + ", ".join(
            f"{x['n_sources']} source{'s' if x['n_sources'] != 1 else ''}: {x['wikis']}" for x in r["listed_by"]))
    for o in r["overlap"]:
        out.append(f"  {o['a']} & {o['b']}: {o['wikis']} wikis in common")

    out += ["", "Last sync per source"]
    out += _table([[s["source"], s["status"], _t(s["started_at"]), s["pages"], s["listings"],
                    _t(s["last_done_at"])] for s in r["syncs"]],
                  ["source", "status", "started", "pages", "listings", "last complete"])
    for s in r["syncs"]:
        if s["error"]:
            out.append(f"  {s['source']} error: {s['error']}")

    c = r["checks"]
    b = c["backlog"]
    out += ["", "Checks (recent)"]
    if c["by_outcome"]:
        out += _table([[x["outcome"], x["n"], x["wikis"],
                        "" if x["median_ms"] is None else round(x["median_ms"])] for x in c["by_outcome"]],
                      ["outcome", "checks", "wikis", "median ms"])
    else:
        out.append("  none")
    if c["errors"]:
        out.append("  failures: " + ", ".join(f"{e['error']} {e['n']}" for e in c["errors"]))
    out.append(f"  due now {b['due']} (over a day late {b['overdue_day']}, over a week {b['overdue_week']}); "
               f"never checked {b['never_checked']}; leased {b['leased']}")

    ch = r["changes"]
    out += ["", "Changes (recent)",
            f"  {ch['wikis_changed']} wiki(s) changed (wikis_changed_since); status now, for wikis whose "
            "status changed: " + (", ".join(f"{s} {n}" for s, n in sorted(ch["status_changes"].items())) or "none")]
    for label, key in (("newly defunct", "newly_defunct"), ("newly online", "newly_online")):
        for x in ch[key]:
            reason = f" ({x['status_reason']})" if x["status_reason"] and key == "newly_defunct" else ""
            out.append(f"  {label}: {x['id']} {x['site_name'] or ''} {x['api_url'] or ''}{reason}".rstrip())

    k = r["conflicts"]
    out += ["", f"Open merge conflicts: {k['open']}"]
    for x in k["latest"]:
        out.append(f"  {x['domain_key']}{x['path']}: wikis {x['wiki_ids']} ({', '.join(x['sources'])})")

    if r["mw_versions"]:
        out += ["", "MediaWiki versions (online wikis): "
                + ", ".join(f"{v['version']} {v['wikis']}" for v in r["mw_versions"])]
    return "\n".join(out)
