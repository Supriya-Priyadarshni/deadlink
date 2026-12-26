"""Write-side database helpers (sync SQLAlchemy). Async code calls these through asyncio.to_thread."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from sqlalchemy import delete, func, insert, literal_column, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from .models import CheckResult, Link, Site


class DuplicateSite(Exception):
    pass


def get_site(session: Session, site_id: int) -> Site | None:
    return session.get(Site, site_id)


def list_sites(session: Session) -> list[Site]:
    return list(session.scalars(select(Site).order_by(Site.name, Site.id)))


def count_sites(session: Session) -> int:
    return session.scalar(select(func.count()).select_from(Site)) or 0


def create_site(session: Session, url: str, name: str, interval: int) -> Site:
    if session.scalar(select(Site.id).where(Site.url == url)):
        raise DuplicateSite(url)
    site = Site(url=url, name=name, check_interval_minutes=interval, is_active=True)
    session.add(site)
    try:
        session.commit()
    except IntegrityError as e:          # lost a race with another request
        session.rollback()
        raise DuplicateSite(url) from e
    return site


def delete_site(session: Session, site_id: int) -> bool:
    res = session.execute(delete(Site).where(Site.id == site_id))
    session.commit()
    return res.rowcount > 0


def upsert_links(session: Session, site_id: int, links: dict[str, str | None], now: datetime | None = None) -> tuple[int, int]:
    """Insert new links, bump last_seen_at on known ones. first_seen_at and source_page are kept.
    Returns (inserted, already_known)."""
    now = now or datetime.now(timezone.utc)
    items = list(links.items())
    inserted = known = 0
    for i in range(0, len(items), 500):
        rows = [{"site_id": site_id, "url": u, "source_page": src, "first_seen_at": now, "last_seen_at": now}
                for u, src in items[i:i + 500]]
        stmt = pg_insert(Link).values(rows)
        stmt = stmt.on_conflict_do_update(constraint="uq_links_site_url", set_={"last_seen_at": stmt.excluded.last_seen_at})
        flags = session.execute(stmt.returning(literal_column("(xmax = 0)"))).scalars().all()   # xmax=0 -> freshly inserted
        inserted += sum(1 for f in flags if f)
        known += sum(1 for f in flags if not f)
    session.commit()
    return inserted, known


def links_for_site(session: Session, site_id: int) -> list[tuple[int, str, str | None]]:
    return [tuple(r) for r in session.execute(select(Link.id, Link.url, Link.source_page).where(Link.site_id == site_id).order_by(Link.id))]


def insert_results(session: Session, rows: list[dict]) -> None:
    if rows:
        session.execute(insert(CheckResult), rows)
    session.commit()


def prune_results(session: Session, older_than_days: int, now: datetime | None = None) -> int:
    """Delete check history older than the retention window. Returns the number of rows removed."""
    cutoff = (now or datetime.now(timezone.utc)) - timedelta(days=older_than_days)
    res = session.execute(delete(CheckResult).where(CheckResult.checked_at < cutoff))
    session.commit()
    return res.rowcount
