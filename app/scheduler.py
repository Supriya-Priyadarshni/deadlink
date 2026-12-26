"""APScheduler glue: one in-process timer, no queue. The database is the source of truth; jobs are rebuilt from it."""
from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.interval import IntervalTrigger
from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker

from .config import Settings
from .models import CheckResult, Link, Site
from .monitor import Monitor

log = logging.getLogger("deadlink.scheduler")


class SchedulerService:
    def __init__(self, settings: Settings, session_factory: sessionmaker[Session], monitor: Monitor):
        self.settings = settings
        self.sf = session_factory
        self.monitor = monitor
        self.scheduler = AsyncIOScheduler(timezone="UTC")

    def start(self) -> None:
        self.scheduler.start()
        if self.settings.retention_days > 0:
            self.scheduler.add_job(self.monitor.prune_history, IntervalTrigger(hours=24, jitter=600), id="prune-history",
                                   replace_existing=True, max_instances=1, coalesce=True,
                                   next_run_time=datetime.now(timezone.utc) + timedelta(minutes=10))
        self.sync_all()

    def shutdown(self) -> None:
        if self.scheduler.running:
            self.scheduler.shutdown(wait=False)

    @staticmethod
    def check_job_id(site_id: int) -> str:
        return f"check-{site_id}"

    @staticmethod
    def crawl_job_id(site_id: int) -> str:
        return f"crawl-{site_id}"

    def sync_all(self) -> None:
        """Make the scheduler match the database: add/replace jobs for active sites, drop the rest."""
        with self.sf() as session:
            sites = list(session.scalars(select(Site)))
            active = {s.id: s for s in sites if s.is_active}
            last_checked = dict(session.execute(
                select(Link.site_id, func.max(CheckResult.checked_at)).join(CheckResult, CheckResult.link_id == Link.id).group_by(Link.site_id)).all())
        for job in self.scheduler.get_jobs():
            kind, _, sid = job.id.partition("-")
            if kind in ("check", "crawl") and sid.isdigit() and int(sid) not in active:
                job.remove()
        for site in active.values():
            self._schedule(site, last_checked.get(site.id))

    def sync_site(self, site_id: int) -> None:
        with self.sf() as session:
            site = session.get(Site, site_id)
            if site is None or not site.is_active:
                self.remove_site(site_id)
                return
            last = session.scalar(select(func.max(CheckResult.checked_at)).join(Link, Link.id == CheckResult.link_id).where(Link.site_id == site_id))
        self._schedule(site, last)

    def remove_site(self, site_id: int) -> None:
        for jid in (self.check_job_id(site_id), self.crawl_job_id(site_id)):
            if self.scheduler.get_job(jid):
                self.scheduler.remove_job(jid)

    def _schedule(self, site: Site, last_checked: datetime | None) -> None:
        now = datetime.now(timezone.utc)
        interval = timedelta(minutes=site.check_interval_minutes)
        # Next check one interval after the last one; a never-checked or overdue site runs shortly after start.
        due = (last_checked + interval) if last_checked else now + timedelta(seconds=20)
        self.scheduler.add_job(self.monitor.safe_check, IntervalTrigger(minutes=site.check_interval_minutes, jitter=15),
                               args=[site.id], id=self.check_job_id(site.id), replace_existing=True,
                               max_instances=1, coalesce=True, misfire_grace_time=300,
                               next_run_time=max(due, now + timedelta(seconds=5)))
        self.scheduler.add_job(self.monitor.recrawl_and_check, IntervalTrigger(hours=self.settings.recrawl_hours, jitter=300),
                               args=[site.id], id=self.crawl_job_id(site.id), replace_existing=True,
                               max_instances=1, coalesce=True, misfire_grace_time=3600,
                               next_run_time=now + timedelta(hours=self.settings.recrawl_hours))
