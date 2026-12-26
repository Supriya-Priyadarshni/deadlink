"""Orchestration: crawl a site, check its links, store history, alert on new breakage."""
from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from datetime import datetime, timezone

from sqlalchemy.orm import Session, sessionmaker

from . import repo
from .alerts import NewlyBroken, Notifier, NullNotifier, SiteSnapshot, find_newly_broken
from .checker import CheckOutcome, check_links
from .config import Settings
from .crawler import crawl
from .limits import HostLimiter
from .queries import latest_status_for_site
from .safe_http import SafeFetcher

log = logging.getLogger("deadlink.monitor")


@dataclass
class CrawlSummary:
    site_id: int
    found: int = 0
    inserted: int = 0
    pages_fetched: int = 0
    pages_failed: int = 0
    truncated: bool = False
    start_error: str | None = None
    skipped: str | None = None


@dataclass
class CheckSummary:
    site_id: int
    checked: int = 0
    counts: dict[str, int] = field(default_factory=dict)
    newly_broken: int = 0
    first_run: bool = False
    skipped: str | None = None


class Monitor:
    def __init__(self, settings: Settings, session_factory: sessionmaker[Session], fetcher: SafeFetcher | None = None,
                 notifier: Notifier | None = None):
        self.settings = settings
        self.sf = session_factory
        self.fetcher = fetcher or SafeFetcher(settings)
        self.notifier = notifier or NullNotifier()
        self.limiter = HostLimiter(settings.per_host_concurrency, settings.global_concurrency)
        self._locks: dict[tuple[str, int], asyncio.Lock] = {}

    def _lock(self, kind: str, site_id: int) -> asyncio.Lock:
        return self._locks.setdefault((kind, site_id), asyncio.Lock())

    async def aclose(self) -> None:
        await self.fetcher.aclose()

    # ---- crawl ---------------------------------------------------------------------------------

    async def crawl_site(self, site_id: int) -> CrawlSummary:
        lock = self._lock("crawl", site_id)
        if lock.locked():
            return CrawlSummary(site_id, skipped="a crawl is already running")
        async with lock:
            site = await asyncio.to_thread(self._load_site, site_id)
            if site is None:
                return CrawlSummary(site_id, skipped="site not found")
            s = self.settings
            res = await crawl(site.url, self.fetcher, self.limiter, max_depth=s.crawl_max_depth, max_pages=s.crawl_max_pages,
                              max_links=s.max_links_per_site, max_body=s.max_body_bytes)
            inserted, known = await asyncio.to_thread(self._save_links, site_id, res.links)
            log.info("crawl %s: %d links (%d new), %d pages ok, %d failed%s", site.name, len(res.links), inserted,
                     res.pages_fetched, res.pages_failed, ", truncated" if res.truncated else "")
            return CrawlSummary(site_id, len(res.links), inserted, res.pages_fetched, res.pages_failed, res.truncated, res.start_error)

    def _load_site(self, site_id: int) -> SiteSnapshot | None:
        with self.sf() as session:
            site = repo.get_site(session, site_id)
            return SiteSnapshot(site.id, site.url, site.name) if site else None

    def _save_links(self, site_id: int, links: dict[str, str | None]) -> tuple[int, int]:
        with self.sf() as session:
            return repo.upsert_links(session, site_id, links)

    # ---- check ---------------------------------------------------------------------------------

    async def check_site(self, site_id: int) -> CheckSummary:
        lock = self._lock("check", site_id)
        if lock.locked():
            return CheckSummary(site_id, skipped="a check is already running")
        async with lock:
            loaded = await asyncio.to_thread(self._load_for_check, site_id)
            if loaded is None:
                return CheckSummary(site_id, skipped="site not found")
            site, links, previous = loaded
            if not links:
                return CheckSummary(site_id, skipped="no links yet (crawl first)")
            s = self.settings
            outcomes = await check_links([(i, u) for i, u, _ in links], self.fetcher, self.limiter,
                                         retries=s.check_retries, backoff=s.retry_backoff_seconds)
            by_id = {i: (u, src) for i, u, src in links}
            has_history = bool(previous)
            newly = find_newly_broken(previous, [(i, by_id[i][0], by_id[i][1], o) for i, o in outcomes], has_history)
            await asyncio.to_thread(self._save_results, outcomes)
            counts: dict[str, int] = {}
            for _, o in outcomes:
                counts[o.result] = counts.get(o.result, 0) + 1
            if newly:
                await self.notifier.notify(site, newly)
            log.info("check %s: %s, %d newly broken%s", site.name, counts, len(newly), "" if has_history else " (first run: no alert)")
            return CheckSummary(site_id, len(outcomes), counts, len(newly), first_run=not has_history)

    def _load_for_check(self, site_id: int):
        with self.sf() as session:
            site = repo.get_site(session, site_id)
            if site is None:
                return None
            return SiteSnapshot(site.id, site.url, site.name), repo.links_for_site(session, site_id), latest_status_for_site(session, site_id)

    def _save_results(self, outcomes: list[tuple[int, CheckOutcome]]) -> None:
        now = datetime.now(timezone.utc)
        rows = [{"link_id": i, "checked_at": o.checked_at or now, "status_code": o.status_code, "response_ms": o.response_ms,
                 "result": o.result, "error_detail": o.error_detail} for i, o in outcomes]
        with self.sf() as session:
            repo.insert_results(session, rows)

    # ---- combined ------------------------------------------------------------------------------

    async def initial_run(self, site_id: int) -> None:
        """Right after a site is added: crawl, then run the first check."""
        try:
            await self.crawl_site(site_id)
            await self.check_site(site_id)
        except Exception:
            log.exception("initial run failed for site %s", site_id)

    async def recrawl_and_check(self, site_id: int) -> None:
        try:
            await self.crawl_site(site_id)
            await self.check_site(site_id)
        except Exception:
            log.exception("recrawl failed for site %s", site_id)

    async def prune_history(self) -> int:
        """Daily housekeeping so history does not grow without bound. Never raises."""
        if self.settings.retention_days <= 0:
            return 0
        try:
            def run() -> int:
                with self.sf() as session:
                    return repo.prune_results(session, self.settings.retention_days)
            removed = await asyncio.to_thread(run)
            log.info("pruned %d check result(s) older than %d days", removed, self.settings.retention_days)
            return removed
        except Exception:
            log.exception("history pruning failed")
            return 0

    async def safe_check(self, site_id: int) -> None:
        """Scheduler entry point: never raises."""
        try:
            await self.check_site(site_id)
        except Exception:
            log.exception("scheduled check failed for site %s", site_id)
