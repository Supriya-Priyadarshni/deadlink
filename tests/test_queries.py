from datetime import datetime, timedelta, timezone

import pytest

from app import queries, repo
from app.models import CheckResult, Link

NOW = datetime(2026, 12, 14, 12, 0, tzinfo=timezone.utc)


def ago(**kw):
    return NOW - timedelta(**kw)


@pytest.fixture()
def site(session):
    return repo.create_site(session, "https://example.com/", "Example", 60)


def add_link(session, site, path):
    link = Link(site_id=site.id, url=f"https://example.com/{path}", source_page="https://example.com/")
    session.add(link)
    session.commit()
    return link


def add_result(session, link, when, result, status=None, ms=None, detail=None):
    session.add(CheckResult(link_id=link.id, checked_at=when, result=result, status_code=status, response_ms=ms, error_detail=detail))
    session.commit()


def test_latest_status_returns_only_the_newest_check_per_link(session, site):
    a, b = add_link(session, site, "a"), add_link(session, site, "b")
    add_result(session, a, ago(hours=3), "ok", 200, 100)
    add_result(session, a, ago(hours=2), "broken", 404, 50)
    add_result(session, a, ago(hours=1), "ok", 200, 90)         # newest -> ok
    add_result(session, b, ago(hours=2), "ok", 200, 10)
    add_result(session, b, ago(hours=1), "timeout", None, None, "slow")
    assert queries.latest_status_for_site(session, site.id) == {a.id: "ok", b.id: "timeout"}


def test_latest_status_breaks_timestamp_ties_by_id(session, site):
    a = add_link(session, site, "a")
    add_result(session, a, ago(hours=1), "ok", 200)
    add_result(session, a, ago(hours=1), "broken", 500)         # same instant, inserted later
    assert queries.latest_status_for_site(session, site.id) == {a.id: "broken"}


def test_latest_status_is_scoped_to_the_site(session, site):
    other = repo.create_site(session, "https://other.com/", "Other", 60)
    mine, theirs = add_link(session, site, "a"), Link(site_id=other.id, url="https://other.com/x")
    session.add(theirs); session.commit()
    add_result(session, mine, ago(hours=1), "ok", 200)
    add_result(session, theirs, ago(hours=1), "broken", 404)
    assert queries.latest_status_for_site(session, site.id) == {mine.id: "ok"}


def test_summary_counts_by_latest_result(session, site):
    links = {n: add_link(session, site, n) for n in "abcdefg"}
    add_result(session, links["a"], ago(hours=1), "ok", 200)
    add_result(session, links["b"], ago(hours=1), "ok", 200)
    add_result(session, links["c"], ago(hours=1), "redirect", 301)
    add_result(session, links["d"], ago(hours=1), "broken", 404)
    add_result(session, links["e"], ago(hours=1), "timeout")
    add_result(session, links["f"], ago(hours=2), "ok", 200)
    add_result(session, links["f"], ago(hours=1), "error", None, None, "dns")
    s = queries.site_summary(session, site.id)                        # link g was never checked
    assert (s["total_links"], s["unchecked"], s["ok"], s["redirect"], s["broken"], s["timeout"], s["error"], s["bad"]) == (7, 1, 2, 1, 1, 1, 1, 3)
    assert s["last_checked_at"] == ago(hours=1)


def test_summary_of_an_empty_site(session, site):
    s = queries.site_summary(session, site.id)
    assert s["total_links"] == 0 and s["bad"] == 0 and s["last_checked_at"] is None


def test_broken_since_is_the_start_of_the_current_failure_streak(session, site):
    a = add_link(session, site, "a")
    add_result(session, a, ago(days=5), "ok", 200)
    add_result(session, a, ago(days=4), "broken", 500)              # streak starts here
    add_result(session, a, ago(days=3), "ok", 200)                  # recovered...
    add_result(session, a, ago(days=2), "broken", 404)              # ...streak that counts starts here
    add_result(session, a, ago(days=1), "timeout")
    rows = queries.broken_links(session, site.id)
    assert len(rows) == 1 and rows[0]["broken_since"] == ago(days=2) and rows[0]["result"] == "timeout"
    assert rows[0]["last_checked_at"] == ago(days=1)


def test_broken_since_for_a_link_that_never_worked(session, site):
    a = add_link(session, site, "a")
    add_result(session, a, ago(days=2), "broken", 404)
    add_result(session, a, ago(days=1), "broken", 404)
    assert queries.broken_links(session, site.id)[0]["broken_since"] == ago(days=2)


def test_broken_list_excludes_working_links_and_orders_oldest_first(session, site):
    old, new, fine = add_link(session, site, "old"), add_link(session, site, "new"), add_link(session, site, "fine")
    add_result(session, old, ago(days=9), "broken", 404)
    add_result(session, new, ago(hours=1), "error", None, None, "x")
    add_result(session, fine, ago(hours=1), "redirect", 301)
    assert [r["url"] for r in queries.broken_links(session, site.id)] == ["https://example.com/old", "https://example.com/new"]


def test_uptime_percentage_and_average_response(session, site):
    a = add_link(session, site, "a")
    for i, (res, ms) in enumerate([("ok", 100), ("ok", 200), ("redirect", 300), ("broken", 50)]):
        add_result(session, a, ago(hours=i + 1), res, 200, ms)
    u = queries.uptime(session, site.id, days=30, now=NOW)
    assert (u["checks"], u["good"], u["uptime_pct"], u["avg_response_ms"]) == (4, 3, 75.0, 200.0)


def test_uptime_window_excludes_old_history(session, site):
    a = add_link(session, site, "a")
    add_result(session, a, ago(days=40), "broken", 500)
    add_result(session, a, ago(days=1), "ok", 200, 10)
    assert queries.uptime(session, site.id, days=30, now=NOW)["uptime_pct"] == 100.0
    assert queries.uptime(session, site.id, days=60, now=NOW)["uptime_pct"] == 50.0


def test_uptime_with_no_history_is_none_not_a_crash(session, site):
    u = queries.uptime(session, site.id, now=NOW)
    assert u["checks"] == 0 and u["uptime_pct"] is None and u["avg_response_ms"] is None


def test_uptime_by_day(session, site):
    a = add_link(session, site, "a")
    add_result(session, a, NOW - timedelta(days=1, hours=1), "ok", 200)
    add_result(session, a, NOW - timedelta(days=1, hours=2), "broken", 500)
    add_result(session, a, NOW - timedelta(hours=1), "ok", 200)
    days = queries.uptime_by_day(session, site.id, days=7, now=NOW)
    assert [(d["checks"], d["uptime_pct"]) for d in days] == [(2, 50.0), (1, 100.0)]


def test_links_with_status_filters_and_orders_broken_first(session, site):
    ok, bad, new = add_link(session, site, "ok"), add_link(session, site, "bad"), add_link(session, site, "new")
    add_result(session, ok, ago(hours=1), "ok", 200)
    add_result(session, bad, ago(hours=1), "broken", 404)
    rows = queries.links_with_status(session, site.id)
    assert [r["url"].rsplit("/", 1)[1] for r in rows] == ["bad", "ok", "new"]     # broken first, unchecked last
    assert [r["result"] for r in queries.links_with_status(session, site.id, "unchecked")] == [None]
    assert [r["result"] for r in queries.links_with_status(session, site.id, "bad")] == ["broken"]
    assert queries.count_links(session, site.id) == 3 and queries.count_links(session, site.id, "ok") == 1
    assert len(queries.links_with_status(session, site.id, limit=1, offset=1)) == 1


def test_unknown_status_filter_is_rejected_not_interpolated(session, site):
    with pytest.raises(ValueError):
        queries.links_with_status(session, site.id, "ok'; DROP TABLE links;--")


def test_link_history_newest_first_and_limited(session, site):
    a = add_link(session, site, "a")
    for i in range(5):
        add_result(session, a, ago(hours=5 - i), "ok", 200, i)
    h = queries.link_history(session, a.id, limit=3)
    assert [x["response_ms"] for x in h] == [4, 3, 2]


def test_upsert_links_is_idempotent_and_keeps_first_seen_and_source(session, site):
    t1, t2 = ago(days=2), ago(days=1)
    assert repo.upsert_links(session, site.id, {"https://example.com/a": "https://example.com/", "https://example.com/b": None}, t1) == (2, 0)
    assert repo.upsert_links(session, site.id, {"https://example.com/a": "https://example.com/other", "https://example.com/c": None}, t2) == (1, 1)
    rows = {l.url: l for l in session.query(Link).filter_by(site_id=site.id)}
    assert len(rows) == 3
    a = rows["https://example.com/a"]
    assert a.first_seen_at == t1 and a.last_seen_at == t2 and a.source_page == "https://example.com/"
    assert rows["https://example.com/c"].first_seen_at == t2


def test_duplicate_site_is_rejected(session, site):
    with pytest.raises(repo.DuplicateSite):
        repo.create_site(session, "https://example.com/", "Again", 30)


def test_deleting_a_site_cascades_to_links_and_history(session, site):
    a = add_link(session, site, "a")
    add_result(session, a, ago(hours=1), "ok", 200)
    assert repo.delete_site(session, site.id)
    assert session.query(Link).count() == 0 and session.query(CheckResult).count() == 0
    assert not repo.delete_site(session, site.id)


def test_prune_removes_only_history_older_than_the_window(session, site):
    a = add_link(session, site, "a")
    add_result(session, a, ago(days=100), "ok", 200)
    add_result(session, a, ago(days=91), "broken", 500)
    add_result(session, a, ago(days=10), "ok", 200)
    assert repo.prune_results(session, 90, now=NOW) == 2
    assert [r["result"] for r in queries.link_history(session, a.id)] == ["ok"]
    assert session.query(Link).count() == 1                  # links themselves are kept
