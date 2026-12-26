"""Read-side SQL: latest status per link (DISTINCT ON), broken list, uptime over history. PostgreSQL."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from sqlalchemy import text
from sqlalchemy.orm import Session

# One row per link: its most recent check. Uses the (link_id, checked_at) index.
LATEST_SQL = """
SELECT DISTINCT ON (cr.link_id)
       cr.link_id, cr.checked_at, cr.status_code, cr.response_ms, cr.result, cr.error_detail
FROM check_results cr
JOIN links l ON l.id = cr.link_id
WHERE l.site_id = :site_id
ORDER BY cr.link_id, cr.checked_at DESC, cr.id DESC
"""

_STATUS_FILTERS = {
    "ok": "latest.result = 'ok'",
    "redirect": "latest.result = 'redirect'",
    "broken": "latest.result = 'broken'",
    "timeout": "latest.result = 'timeout'",
    "error": "latest.result = 'error'",
    "bad": "latest.result IN ('broken','timeout','error')",
    "unchecked": "latest.link_id IS NULL",
}


def latest_status_for_site(session: Session, site_id: int) -> dict[int, str]:
    rows = session.execute(text(LATEST_SQL), {"site_id": site_id}).all()
    return {r.link_id: r.result for r in rows}


def links_with_status(session: Session, site_id: int, status: str | None = None, limit: int = 100, offset: int = 0) -> list[dict]:
    if status and status not in _STATUS_FILTERS:
        raise ValueError(f"unknown status filter: {status}")
    sql = f"""
    WITH latest AS ({LATEST_SQL})
    SELECT l.id, l.url, l.source_page, l.first_seen_at, l.last_seen_at,
           latest.result, latest.status_code, latest.response_ms, latest.error_detail, latest.checked_at
    FROM links l
    LEFT JOIN latest ON latest.link_id = l.id
    WHERE l.site_id = :site_id {("AND " + _STATUS_FILTERS[status]) if status else ""}
    ORDER BY (latest.result IN ('broken','timeout','error')) DESC NULLS LAST, l.url
    LIMIT :limit OFFSET :offset
    """
    rows = session.execute(text(sql), {"site_id": site_id, "limit": limit, "offset": offset}).mappings().all()
    return [dict(r) for r in rows]


def count_links(session: Session, site_id: int, status: str | None = None) -> int:
    sql = f"""
    WITH latest AS ({LATEST_SQL})
    SELECT count(*) FROM links l LEFT JOIN latest ON latest.link_id = l.id
    WHERE l.site_id = :site_id {("AND " + _STATUS_FILTERS[status]) if status else ""}
    """
    return session.execute(text(sql), {"site_id": site_id}).scalar_one()


def site_summary(session: Session, site_id: int) -> dict:
    """Counts of links by their latest result."""
    sql = f"""
    WITH latest AS ({LATEST_SQL})
    SELECT count(*) AS total_links,
           count(*) FILTER (WHERE latest.link_id IS NULL) AS unchecked,
           count(*) FILTER (WHERE latest.result = 'ok') AS ok,
           count(*) FILTER (WHERE latest.result = 'redirect') AS redirect,
           count(*) FILTER (WHERE latest.result = 'broken') AS broken,
           count(*) FILTER (WHERE latest.result = 'timeout') AS timeout,
           count(*) FILTER (WHERE latest.result = 'error') AS error,
           max(latest.checked_at) AS last_checked_at
    FROM links l LEFT JOIN latest ON latest.link_id = l.id
    WHERE l.site_id = :site_id
    """
    row = dict(session.execute(text(sql), {"site_id": site_id}).mappings().one())
    row["bad"] = row["broken"] + row["timeout"] + row["error"]
    return row


def broken_links(session: Session, site_id: int) -> list[dict]:
    """Links whose latest check failed, with how long they have been failing (since the last good check)."""
    sql = f"""
    WITH latest AS ({LATEST_SQL}),
    last_good AS (
        SELECT cr.link_id, max(cr.checked_at) AS at
        FROM check_results cr JOIN links l ON l.id = cr.link_id
        WHERE l.site_id = :site_id AND cr.result IN ('ok','redirect')
        GROUP BY cr.link_id
    )
    SELECT l.id, l.url, l.source_page, latest.result, latest.status_code, latest.error_detail,
           latest.checked_at AS last_checked_at,
           (SELECT min(c2.checked_at) FROM check_results c2
             WHERE c2.link_id = l.id AND c2.checked_at > COALESCE(lg.at, '-infinity'::timestamptz)) AS broken_since
    FROM latest
    JOIN links l ON l.id = latest.link_id
    LEFT JOIN last_good lg ON lg.link_id = l.id
    WHERE latest.result IN ('broken','timeout','error')
    ORDER BY broken_since ASC, l.url
    """
    return [dict(r) for r in session.execute(text(sql), {"site_id": site_id}).mappings().all()]


def uptime(session: Session, site_id: int, days: int = 30, now: datetime | None = None) -> dict:
    """Share of checks in the window that succeeded (ok or redirect), plus the average response time."""
    since = (now or datetime.now(timezone.utc)) - timedelta(days=days)
    sql = """
    SELECT count(*) AS checks,
           count(*) FILTER (WHERE cr.result IN ('ok','redirect')) AS good,
           avg(cr.response_ms) FILTER (WHERE cr.result IN ('ok','redirect')) AS avg_ms
    FROM check_results cr JOIN links l ON l.id = cr.link_id
    WHERE l.site_id = :site_id AND cr.checked_at >= :since
    """
    r = session.execute(text(sql), {"site_id": site_id, "since": since}).mappings().one()
    checks, good = r["checks"], r["good"]
    return {"days": days, "checks": checks, "good": good,
            "uptime_pct": round(100.0 * good / checks, 2) if checks else None,
            "avg_response_ms": round(float(r["avg_ms"]), 1) if r["avg_ms"] is not None else None}


def uptime_by_day(session: Session, site_id: int, days: int = 30, now: datetime | None = None) -> list[dict]:
    since = (now or datetime.now(timezone.utc)) - timedelta(days=days)
    sql = """
    SELECT date_trunc('day', cr.checked_at AT TIME ZONE 'UTC')::date AS day,
           count(*) AS checks,
           count(*) FILTER (WHERE cr.result IN ('ok','redirect')) AS good
    FROM check_results cr JOIN links l ON l.id = cr.link_id
    WHERE l.site_id = :site_id AND cr.checked_at >= :since
    GROUP BY 1 ORDER BY 1
    """
    return [{"day": r["day"], "checks": r["checks"], "good": r["good"],
             "uptime_pct": round(100.0 * r["good"] / r["checks"], 2)}
            for r in session.execute(text(sql), {"site_id": site_id, "since": since}).mappings().all()]


def link_history(session: Session, link_id: int, limit: int = 50) -> list[dict]:
    sql = """
    SELECT checked_at, status_code, response_ms, result, error_detail
    FROM check_results WHERE link_id = :link_id
    ORDER BY checked_at DESC, id DESC LIMIT :limit
    """
    return [dict(r) for r in session.execute(text(sql), {"link_id": link_id, "limit": limit}).mappings().all()]
