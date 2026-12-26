from dataclasses import replace
from datetime import datetime, timedelta, timezone

import pytest

from app import repo
from app.models import CheckResult, Link
from app.monitor import Monitor
from app.scheduler import SchedulerService
from tests.helpers import MockWeb, RecordingNotifier, make_fetcher


@pytest.fixture()
async def svc(settings, sf):
    monitor = Monitor(settings, sf, fetcher=make_fetcher(settings, MockWeb({})), notifier=RecordingNotifier())
    service = SchedulerService(settings, sf, monitor)
    service.start()
    yield service
    service.shutdown()


def make_site(sf, url, interval=60, active=True):
    with sf() as s:
        site = repo.create_site(s, url, url, interval)
        site.is_active = active
        s.commit()
        return site.id


def job_ids(svc):
    return sorted(j.id for j in svc.scheduler.get_jobs() if j.id != "prune-history")


async def test_only_active_sites_get_jobs(svc, sf):
    a, b = make_site(sf, "https://a.example.com/"), make_site(sf, "https://b.example.com/", active=False)
    svc.sync_all()
    assert job_ids(svc) == [f"check-{a}", f"crawl-{a}"]


async def test_job_uses_the_sites_interval_and_safe_options(svc, sf):
    sid = make_site(sf, "https://a.example.com/", interval=15)
    svc.sync_all()
    job = svc.scheduler.get_job(f"check-{sid}")
    assert job.trigger.interval == timedelta(minutes=15)
    assert job.max_instances == 1 and job.coalesce is True              # never overlap; collapse missed runs into one
    assert job.args == (sid,)


async def test_never_checked_site_runs_soon(svc, sf):
    sid = make_site(sf, "https://a.example.com/")
    svc.sync_all()
    delta = svc.scheduler.get_job(f"check-{sid}").next_run_time - datetime.now(timezone.utc)
    assert timedelta(seconds=5) <= delta <= timedelta(seconds=30)


async def test_next_check_follows_the_last_check(svc, sf):
    sid = make_site(sf, "https://a.example.com/", interval=60)
    with sf() as s:
        link = Link(site_id=sid, url="https://a.example.com/")
        s.add(link); s.commit()
        s.add(CheckResult(link_id=link.id, checked_at=datetime.now(timezone.utc) - timedelta(minutes=20), result="ok", status_code=200))
        s.commit()
    svc.sync_all()
    delta = svc.scheduler.get_job(f"check-{sid}").next_run_time - datetime.now(timezone.utc)
    assert timedelta(minutes=38) <= delta <= timedelta(minutes=41)      # 60 - 20


async def test_overdue_site_runs_soon_after_a_restart(svc, sf):
    sid = make_site(sf, "https://a.example.com/", interval=10)
    with sf() as s:
        link = Link(site_id=sid, url="https://a.example.com/")
        s.add(link); s.commit()
        s.add(CheckResult(link_id=link.id, checked_at=datetime.now(timezone.utc) - timedelta(hours=5), result="ok", status_code=200))
        s.commit()
    svc.sync_all()
    assert svc.scheduler.get_job(f"check-{sid}").next_run_time - datetime.now(timezone.utc) < timedelta(seconds=30)


async def test_changing_the_interval_replaces_the_job(svc, sf):
    sid = make_site(sf, "https://a.example.com/", interval=60)
    svc.sync_all()
    from app.models import Site
    with sf() as s:
        s.get(Site, sid).check_interval_minutes = 5
        s.commit()
    svc.sync_site(sid)
    assert svc.scheduler.get_job(f"check-{sid}").trigger.interval == timedelta(minutes=5) and len(job_ids(svc)) == 2


async def test_pausing_removes_jobs_and_resuming_restores_them(svc, sf):
    from app.models import Site
    sid = make_site(sf, "https://a.example.com/")
    svc.sync_all()
    with sf() as s:
        s.get(Site, sid).is_active = False
        s.commit()
    svc.sync_site(sid)
    assert job_ids(svc) == []
    with sf() as s:
        s.get(Site, sid).is_active = True
        s.commit()
    svc.sync_site(sid)
    assert job_ids(svc) == [f"check-{sid}", f"crawl-{sid}"]


async def test_deleted_sites_are_dropped_on_resync(svc, sf):
    a, b = make_site(sf, "https://a.example.com/"), make_site(sf, "https://b.example.com/")
    svc.sync_all()
    with sf() as s:
        repo.delete_site(s, a)
    svc.sync_all()
    assert job_ids(svc) == [f"check-{b}", f"crawl-{b}"]
    svc.remove_site(b); svc.remove_site(b)                              # idempotent
    assert job_ids(svc) == []


async def test_sync_site_for_a_missing_site_is_a_noop(svc):
    svc.sync_site(424242)
    assert job_ids(svc) == []


async def test_recrawl_job_uses_the_configured_period(settings, sf):
    s = replace(settings, recrawl_hours=6)
    svc = SchedulerService(s, sf, Monitor(s, sf, fetcher=make_fetcher(s, MockWeb({})), notifier=RecordingNotifier()))
    svc.start()
    try:
        sid = make_site(sf, "https://a.example.com/")
        svc.sync_all()
        assert svc.scheduler.get_job(f"crawl-{sid}").trigger.interval == timedelta(hours=6)
    finally:
        svc.shutdown()


async def test_scheduled_job_really_runs_the_check(settings, sf):
    """Fire the job function the scheduler holds and see rows appear (what the timer would do)."""
    web = MockWeb({"example.com/": __import__("tests.helpers", fromlist=["html"]).html("/a"), })
    monitor = Monitor(settings, sf, fetcher=make_fetcher(settings, web), notifier=RecordingNotifier())
    sid = make_site(sf, "https://example.com/")
    await monitor.crawl_site(sid)
    svc = SchedulerService(settings, sf, monitor)
    svc.start()
    try:
        svc.sync_all()
        job = svc.scheduler.get_job(f"check-{sid}")
        await job.func(*job.args)
    finally:
        svc.shutdown()
    with sf() as s:
        assert s.query(CheckResult).count() == 2


async def test_housekeeping_job_is_scheduled_unless_retention_is_off(settings, sf):
    for days, expect in ((90, True), (0, False)):
        s = replace(settings, retention_days=days)
        svc = SchedulerService(s, sf, Monitor(s, sf, fetcher=make_fetcher(s, MockWeb({})), notifier=RecordingNotifier()))
        svc.start()
        try:
            assert (svc.scheduler.get_job("prune-history") is not None) is expect
        finally:
            svc.shutdown()
