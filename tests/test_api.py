import pytest
from fastapi.testclient import TestClient

from app.main import create_app
from app.monitor import Monitor
from tests.helpers import FakeResolver, MockWeb, Page, RecordingNotifier, html, make_fetcher, redirect

PAGES = {
    "example.com/": html("/about", "/missing", "/moved"),
    "example.com/about": html("/"),
    "example.com/moved": redirect("/about"),
}


@pytest.fixture()
def env(settings, sf):
    web = MockWeb(dict(PAGES))
    resolver = FakeResolver({"intranet.example.com": ["10.0.0.5"], "localhost": ["127.0.0.1"], "2130706433": ["127.0.0.1"]})  # what getaddrinfo would say
    notifier = RecordingNotifier()
    monitor = Monitor(settings, sf, fetcher=make_fetcher(settings, web, resolver), notifier=notifier)
    app = create_app(settings, monitor=monitor)
    with TestClient(app) as client:
        yield client, web, notifier


def add(client, url="https://example.com/", **kw):
    return client.post("/api/sites", json={"url": url, **kw})


def test_health(env):
    client, *_ = env
    assert client.get("/healthz").json()["status"] == "ok"


def test_add_site_crawls_and_checks_in_the_background(env):
    client, web, _ = env
    r = add(client, name="Example")
    assert r.status_code == 201
    site = r.json()
    assert site["name"] == "Example" and site["check_interval_minutes"] == 60 and site["is_active"] is True
    detail = client.get(f"/api/sites/{site['id']}").json()
    assert detail["summary"]["total_links"] == 4 and detail["summary"]["broken"] == 1 and detail["summary"]["redirect"] == 1
    assert client.get(f"/api/sites/{site['id']}/broken").json()[0]["url"] == "https://example.com/missing"


def test_url_is_normalized_and_scheme_defaults_to_https(env):
    client, *_ = env
    r = add(client, "Example.COM")
    assert r.status_code == 201 and r.json()["url"] == "https://example.com/" and r.json()["name"] == "example.com"


@pytest.mark.parametrize("url", ["http://localhost/", "http://127.0.0.1:8000/", "http://169.254.169.254/latest/meta-data/",
                                 "http://10.0.0.1/", "http://[::1]/", "http://intranet.example.com/", "http://2130706433/"])
def test_internal_targets_are_refused_at_registration(env, url):
    client, web, _ = env
    r = add(client, url)
    assert r.status_code == 400 and ("not allowed" in r.json()["detail"] or "resolve" in r.json()["detail"])
    assert web.calls == [] and client.get("/api/sites").json() == []


@pytest.mark.parametrize("url", ["ftp://example.com/", "file:///etc/passwd", "javascript:alert(1)", "not a url at all"])
def test_non_http_urls_are_refused(env, url):
    client, *_ = env
    assert add(client, url).status_code in (400, 422)


def test_unresolvable_host_is_a_400(env, settings):
    client, *_ = env
    client.app.state.monitor.fetcher.guard.resolver = FakeResolver(fail={"nxdomain.example.com"})
    r = add(client, "https://nxdomain.example.com/")
    assert r.status_code == 400 and "resolve" in r.json()["detail"]


def test_duplicate_is_409(env):
    client, *_ = env
    assert add(client).status_code == 201 and add(client).status_code == 409
    assert add(client, "https://EXAMPLE.com").status_code == 409


def test_interval_validation(env):
    client, *_ = env
    assert add(client, check_interval_minutes=1).status_code == 400            # below the configured minimum (5)
    assert add(client, check_interval_minutes=0).status_code == 422
    assert add(client, check_interval_minutes=99999).status_code == 422
    assert add(client, check_interval_minutes=15).json()["check_interval_minutes"] == 15


def test_site_limit(settings, sf):
    from dataclasses import replace
    web = MockWeb(dict(PAGES))
    monitor = Monitor(settings, sf, fetcher=make_fetcher(settings, web), notifier=RecordingNotifier())
    with TestClient(create_app(replace(settings, max_sites=1), monitor=monitor)) as client:
        assert add(client).status_code == 201
        r = add(client, "https://second.example.org/")
        assert r.status_code == 409 and "limit" in r.json()["detail"]


def test_list_get_patch_delete(env):
    client, *_ = env
    sid = add(client, name="A").json()["id"]
    assert [s["id"] for s in client.get("/api/sites").json()] == [sid]
    r = client.patch(f"/api/sites/{sid}", json={"name": "Renamed", "check_interval_minutes": 30, "is_active": False})
    assert r.status_code == 200 and (r.json()["name"], r.json()["check_interval_minutes"], r.json()["is_active"]) == ("Renamed", 30, False)
    assert client.patch(f"/api/sites/{sid}", json={"check_interval_minutes": 2}).status_code == 422
    assert client.patch(f"/api/sites/{sid}", json={"name": ""}).status_code == 422
    assert client.delete(f"/api/sites/{sid}").status_code == 204
    assert client.get(f"/api/sites/{sid}").status_code == 404 and client.delete(f"/api/sites/{sid}").status_code == 404
    assert client.get(f"/api/sites/{sid}/links").status_code == 404


def test_links_endpoint_filters_and_paginates(env):
    client, *_ = env
    sid = add(client).json()["id"]
    all_ = client.get(f"/api/sites/{sid}/links").json()
    assert all_["total"] == 4 and all_["items"][0]["result"] == "broken"          # broken first
    assert client.get(f"/api/sites/{sid}/links?status=bad").json()["total"] == 1
    assert client.get(f"/api/sites/{sid}/links?status=ok").json()["total"] == 2
    page = client.get(f"/api/sites/{sid}/links?limit=2&offset=2").json()
    assert page["total"] == 4 and len(page["items"]) == 2
    assert client.get(f"/api/sites/{sid}/links?status=nonsense").status_code == 422
    assert client.get(f"/api/sites/{sid}/links?limit=0").status_code == 422


def test_uptime_and_history_endpoints(env):
    client, *_ = env
    sid = add(client).json()["id"]
    client.post(f"/api/sites/{sid}/check")
    up = client.get(f"/api/sites/{sid}/uptime?days=7").json()
    assert up["checks"] == 8 and up["uptime_pct"] == 75.0 and len(up["by_day"]) == 1
    link_id = client.get(f"/api/sites/{sid}/links").json()["items"][0]["id"]
    hist = client.get(f"/api/links/{link_id}/history").json()
    assert len(hist) == 2 and hist[0]["result"] == "broken"
    assert client.get("/api/links/999999/history").status_code == 404


def test_manual_check_alerts_on_new_breakage(env):
    client, web, notifier = env
    sid = add(client).json()["id"]
    assert notifier.calls == []                                                # first run never alerts
    web.set("example.com/about", Page(status=500))
    assert client.post(f"/api/sites/{sid}/check").status_code == 202
    assert [b.url for b in notifier.calls[0][1]] == ["https://example.com/about", "https://example.com/moved"]


def test_manual_crawl_finds_new_pages(env):
    client, web, _ = env
    sid = add(client).json()["id"]
    web.set("example.com/about", html("/", "/brand-new"))
    assert client.post(f"/api/sites/{sid}/crawl").status_code == 202
    assert client.get(f"/api/sites/{sid}").json()["summary"]["total_links"] == 5
    assert client.post("/api/sites/9999/crawl").status_code == 404 and client.post("/api/sites/9999/check").status_code == 404


# ---- dashboard -----------------------------------------------------------------------------------

def test_dashboard_pages_render(env):
    client, *_ = env
    assert "No sites yet" in client.get("/").text
    sid = add(client, name="My <Site>").json()["id"]
    index = client.get("/").text
    assert "My &lt;Site&gt;" in index and "1 broken" in index                   # names are escaped
    page = client.get(f"/sites/{sid}")
    assert page.status_code == 200 and "https://example.com/missing" in page.text and "Broken links (1)" in page.text
    assert client.get(f"/sites/{sid}?status=bad").status_code == 200 and client.get(f"/sites/{sid}?status=zzz").status_code == 422
    link_id = client.get(f"/api/sites/{sid}/links").json()["items"][0]["id"]
    assert "Check history" in client.get(f"/links/{link_id}").text
    assert client.get("/sites/9999").status_code == 404 and client.get("/links/9999").status_code == 404


def test_dashboard_forms(env):
    client, *_ = env
    r = client.post("/sites", data={"url": "example.com", "name": "", "check_interval_minutes": "60"}, follow_redirects=False)
    assert r.status_code == 303
    sid = int(r.headers["location"].rsplit("/", 1)[1])
    bad = client.post("/sites", data={"url": "http://127.0.0.1/", "name": "", "check_interval_minutes": "60"})
    assert bad.status_code == 400 and "not allowed" in bad.text and "http://127.0.0.1/" in bad.text   # error shown, input kept
    for action in ("check", "crawl", "toggle"):
        assert client.post(f"/sites/{sid}/{action}", follow_redirects=False).status_code == 303
    assert "paused" in client.get(f"/sites/{sid}").text.lower()
    assert client.post(f"/sites/{sid}/delete", follow_redirects=False).status_code == 303
    assert client.get(f"/sites/{sid}").status_code == 404


def test_openapi_lists_the_api(env):
    client, *_ = env
    paths = client.get("/openapi.json").json()["paths"]
    assert "/api/sites" in paths and "/api/sites/{site_id}/broken" in paths and "/sites" not in paths   # form routes are hidden
