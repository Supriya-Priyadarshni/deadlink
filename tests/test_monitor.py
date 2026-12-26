"""Orchestration against real PostgreSQL with a fake web: crawl -> check -> history -> alerts."""
import pytest
from sqlalchemy import func, select

from app import queries, repo
from app.models import CheckResult, Link
from app.monitor import Monitor
from tests.helpers import MockWeb, Page, RecordingNotifier, html, make_fetcher, redirect

SITE_PAGES = {
    "example.com/": html("/about", "/pricing", "/old", "https://other.org/x"),
    "example.com/about": html("/team", "/"),
    "example.com/pricing": html(),
    "example.com/team": html(),
    "example.com/old": redirect("/pricing"),
}


@pytest.fixture()
def env(settings, sf):
    web = MockWeb({k: v for k, v in SITE_PAGES.items()})
    notifier = RecordingNotifier()
    mon = Monitor(settings, sf, fetcher=make_fetcher(settings, web), notifier=notifier)
    with sf() as s:
        site = repo.create_site(s, "https://example.com/", "Example", 60)
    return mon, web, notifier, site.id


def results(sf, link_url=None):
    with sf() as s:
        q = select(Link.url, CheckResult.result, CheckResult.status_code).join(CheckResult, CheckResult.link_id == Link.id).order_by(CheckResult.id)
        if link_url:
            q = q.where(Link.url == link_url)
        return [tuple(r) for r in s.execute(q)]


async def test_crawl_stores_internal_links_only(env, sf):
    mon, web, _, sid = env
    summary = await mon.crawl_site(sid)
    with sf() as s:
        urls = {l.url for l in s.query(Link)}
    assert urls == {f"https://example.com/{p}" for p in ("", "about", "pricing", "old", "team")}
    assert (summary.found, summary.inserted, summary.pages_failed) == (5, 5, 0)


async def test_recrawl_is_idempotent(env, sf):
    mon, _, _, sid = env
    await mon.crawl_site(sid)
    again = await mon.crawl_site(sid)
    with sf() as s:
        assert s.query(Link).count() == 5
    assert again.inserted == 0


async def test_recrawl_picks_up_new_pages_and_keeps_old_links(env, sf):
    mon, web, _, sid = env
    await mon.crawl_site(sid)
    web.set("example.com/pricing", html("/careers"))
    await mon.crawl_site(sid)
    with sf() as s:
        urls = {l.url for l in s.query(Link)}
    assert "https://example.com/careers" in urls and len(urls) == 6


async def test_check_records_a_result_per_link_with_classification(env, sf):
    mon, _, notifier, sid = env
    await mon.crawl_site(sid)
    summary = await mon.check_site(sid)
    assert summary.checked == 5 and summary.counts == {"ok": 4, "redirect": 1} and summary.first_run
    assert ("https://example.com/old", "redirect", 301) in results(sf)
    assert notifier.calls == []


async def test_history_accumulates(env, sf):
    mon, _, _, sid = env
    await mon.crawl_site(sid)
    for _ in range(3):
        await mon.check_site(sid)
    assert len(results(sf, "https://example.com/about")) == 3
    with sf() as s:
        assert queries.uptime(s, sid)["checks"] == 15


async def test_first_run_with_dead_links_sends_no_flood(env, sf):
    mon, web, notifier, sid = env
    web.set("example.com/team", Page(status=404))
    await mon.crawl_site(sid)
    summary = await mon.check_site(sid)
    assert summary.counts["broken"] == 1 and summary.newly_broken == 0 and notifier.calls == []
    with sf() as s:
        assert [b["url"] for b in queries.broken_links(s, sid)] == ["https://example.com/team"]


async def test_ok_to_broken_sends_exactly_one_alert_then_stays_quiet(env, sf):
    mon, web, notifier, sid = env
    await mon.crawl_site(sid)
    await mon.check_site(sid)                                   # baseline: all fine
    web.set("example.com/pricing", Page(status=500))
    web.set("example.com/team", Page(status=404))
    s2 = await mon.check_site(sid)
    assert s2.newly_broken == 3 and len(notifier.calls) == 1    # one digest, not one email per link
    site, broken = notifier.calls[0]
    # /old redirects to /pricing, so it breaks too: it used to be a (working) redirect
    assert site.name == "Example" and sorted(b.url for b in broken) == ["https://example.com/old", "https://example.com/pricing", "https://example.com/team"]
    assert {b.url: b.previous_result for b in broken}["https://example.com/old"] == "redirect"
    assert {b.previous_result for b in broken} == {"ok", "redirect"}
    s3 = await mon.check_site(sid)                              # still broken: no new alert
    assert s3.newly_broken == 0 and len(notifier.calls) == 1


async def test_recovery_then_a_second_break_alerts_again(env, sf):
    mon, web, notifier, sid = env
    await mon.crawl_site(sid)
    await mon.check_site(sid)
    web.set("example.com/team", Page(status=404)); await mon.check_site(sid)
    web.set("example.com/team", html());           await mon.check_site(sid)     # fixed
    web.set("example.com/team", Page(status=410)); await mon.check_site(sid)     # broken again
    assert len(notifier.calls) == 2


async def test_timeout_and_dns_failures_alert_too(env, sf):
    import httpx
    mon, web, notifier, sid = env
    await mon.crawl_site(sid)
    await mon.check_site(sid)
    web.set("example.com/team", Page(exc=httpx.ReadTimeout("slow")))
    await mon.check_site(sid)
    assert notifier.calls[0][1][0].result == "timeout"


async def test_link_discovered_later_that_is_already_broken_alerts(env, sf):
    mon, web, notifier, sid = env
    await mon.crawl_site(sid)
    await mon.check_site(sid)
    web.set("example.com/pricing", html("/new-page"))
    web.set("example.com/new-page", Page(status=404))
    await mon.crawl_site(sid)
    await mon.check_site(sid)
    assert [b.url for b in notifier.calls[0][1]] == ["https://example.com/new-page"]
    assert notifier.calls[0][1][0].previous_result is None


async def test_check_without_links_is_skipped(env):
    mon, _, _, sid = env
    assert (await mon.check_site(sid)).skipped == "no links yet (crawl first)"


async def test_unknown_site_is_skipped(env):
    mon, *_ = env
    assert (await mon.check_site(9999)).skipped == "site not found" and (await mon.crawl_site(9999)).skipped == "site not found"


async def test_overlapping_checks_for_one_site_do_not_double_run(env, sf):
    import asyncio
    mon, web, _, sid = env
    await mon.crawl_site(sid)
    web.set("example.com/about", Page(delay=0.2))
    a, b = await asyncio.gather(mon.check_site(sid), mon.check_site(sid))
    assert sorted([a.skipped is None, b.skipped is None]) == [False, True]
    assert len(results(sf, "https://example.com/about")) == 1


async def test_initial_run_crawls_then_checks(env, sf):
    mon, _, _, sid = env
    await mon.initial_run(sid)
    assert len(results(sf)) == 5


async def test_scheduler_entry_points_swallow_errors(env, monkeypatch):
    mon, *_ = env

    async def boom(*a, **k): raise RuntimeError("db down")
    monkeypatch.setattr(mon, "check_site", boom)
    await mon.safe_check(1)                                    # must not raise (APScheduler would log and carry on, but be explicit)
    monkeypatch.setattr(mon, "crawl_site", boom)
    await mon.recrawl_and_check(1); await mon.initial_run(1)


async def test_notifier_failure_does_not_lose_the_results(env, sf):
    mon, web, _, sid = env

    class Boom:
        async def notify(self, *a): raise RuntimeError("smtp exploded")

    await mon.crawl_site(sid); await mon.check_site(sid)
    mon.notifier = Boom()
    web.set("example.com/team", Page(status=500))
    with pytest.raises(RuntimeError):
        await mon.check_site(sid)
    assert any(r[1] == "broken" for r in results(sf, "https://example.com/team"))   # saved before notifying


async def test_prune_history_job_runs_and_never_raises(env, sf, monkeypatch):
    mon, _, _, sid = env
    await mon.crawl_site(sid); await mon.check_site(sid)
    assert await mon.prune_history() == 0                      # everything is recent
    def boom(*a, **k): raise RuntimeError("db down")
    monkeypatch.setattr(repo, "prune_results", boom)
    assert await mon.prune_history() == 0
