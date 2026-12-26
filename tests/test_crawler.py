import pytest

from app.crawler import crawl, extract_links, normalize_url, same_site
from app.limits import HostLimiter
from tests.helpers import FakeResolver, MockWeb, Page, html, make_fetcher, redirect


@pytest.mark.parametrize("raw,base,expected", [
    ("/about", "https://Example.com/", "https://example.com/about"),
    ("about", "https://example.com/dir/page", "https://example.com/dir/about"),
    ("../up", "https://example.com/a/b/c", "https://example.com/a/up"),
    ("//cdn.example.com/x", "https://example.com/", "https://cdn.example.com/x"),
    ("https://EXAMPLE.com:443/Path?Q=1#frag", None, "https://example.com/Path?Q=1"),
    ("http://example.com:80", None, "http://example.com/"),
    ("http://example.com:8080/x", None, "http://example.com:8080/x"),
    ("https://example.com/a b", None, "https://example.com/a%20b"),
    ("https://example.com/a%20b", None, "https://example.com/a%20b"),
    ("https://user:pw@example.com/x", None, "https://example.com/x"),
    ("https://example.com./x", None, "https://example.com/x"),
    ("https://bücher.example/x", None, "https://xn--bcher-kva.example/x"),
    ("?page=2", "https://example.com/list", "https://example.com/list?page=2"),
])
def test_normalize_url(raw, base, expected):
    assert normalize_url(raw, base) == expected


@pytest.mark.parametrize("raw", ["", "   ", "#top", "mailto:a@b.c", "tel:+123", "javascript:void(0)", "data:text/html,x",
                                 "ftp://example.com/f", "file:///etc/passwd", "http://", "https://example.com:99999/", "whatsapp://send",
                                 "https://not a url at all/", "https://exa mple.com/", "https://ex%61mple.com/", "https://[::zz]/", "https://-bad-.example/x"])
def test_normalize_rejects_non_web_links(raw):
    assert normalize_url(raw, "https://example.com/") is None


def test_overlong_urls_are_dropped():
    assert normalize_url("https://example.com/" + "a" * 2500) is None


def test_same_site_treats_www_as_the_same_but_not_other_subdomains():
    allowed = {"example.com"}
    assert same_site("https://www.example.com/x", allowed) and same_site("http://EXAMPLE.com/", allowed)
    assert not same_site("https://blog.example.com/", allowed) and not same_site("https://example.org/", allowed)
    assert not same_site("https://notexample.com/", allowed)


def test_extract_links_dedupes_resolves_and_honours_base_tag():
    page = ('<base href="https://example.com/docs/"><a href="a">1</a><a href="a#x">dup</a><a href="/root">2</a>'
            '<a href="mailto:x@y.z">m</a><a>nohref</a><a href="https://other.org/">ext</a>')
    assert extract_links(page, "https://example.com/start") == ["https://example.com/docs/a", "https://example.com/root", "https://other.org/"]


@pytest.fixture()
def limiter():
    return HostLimiter(5, 20)


SITE = {
    "example.com/": html("/a", "/b", "https://other.org/ext", "mailto:x@y.z", "/file.pdf"),
    "example.com/a": html("/a/deep", "/"),
    "example.com/b": html("/b/deeper"),
    "example.com/a/deep": html("/a/deep/deeper"),
    "example.com/a/deep/deeper": html("/too-far"),
    "example.com/b/deeper": html(),
}


async def test_crawl_collects_same_domain_links_with_source_page(fast, limiter):
    web = MockWeb(dict(SITE))
    res = await crawl("https://example.com/", make_fetcher(fast, web), limiter, max_depth=2)
    assert set(res.links) == {"https://example.com/", "https://example.com/a", "https://example.com/b", "https://example.com/file.pdf",
                              "https://example.com/a/deep", "https://example.com/b/deeper", "https://example.com/a/deep/deeper"}
    assert res.links["https://example.com/"] is None
    assert res.links["https://example.com/a"] == "https://example.com/"
    assert res.links["https://example.com/a/deep"] == "https://example.com/a"
    assert not any("other.org" in u or "mailto" in u for u in res.links)


async def test_crawl_respects_depth_and_does_not_fetch_beyond_it(fast, limiter):
    web = MockWeb(dict(SITE))
    res = await crawl("https://example.com/", make_fetcher(fast, web), limiter, max_depth=1)
    assert "https://example.com/a/deep/deeper" not in res.links
    assert "https://example.com/a/deep" in res.links        # recorded (seen on a depth-1 page) ...
    assert "example.com/a/deep" not in web.calls             # ... but not fetched
    assert "example.com/file.pdf" not in web.calls           # non-HTML is recorded, never parsed


async def test_crawl_depth_zero_only_reads_the_homepage(fast, limiter):
    web = MockWeb(dict(SITE))
    res = await crawl("https://example.com/", make_fetcher(fast, web), limiter, max_depth=0)
    assert web.calls == ["example.com/"] and "https://example.com/a" in res.links


async def test_crawl_page_budget(fast, limiter):
    web = MockWeb(dict(SITE))
    res = await crawl("https://example.com/", make_fetcher(fast, web), limiter, max_depth=5, max_pages=2)
    assert len(web.calls) == 2 and res.truncated


async def test_crawl_link_budget(fast, limiter):
    many = {"example.com/": html(*[f"/p{i}" for i in range(50)])}
    res = await crawl("https://example.com/", make_fetcher(fast, MockWeb(many)), limiter, max_depth=1, max_links=10)
    assert len(res.links) == 10 and res.truncated


async def test_homepage_down_still_records_the_start_url(fast, limiter):
    web = MockWeb({"example.com/": Page(status=503)})
    res = await crawl("https://example.com/", make_fetcher(fast, web), limiter)
    assert list(res.links) == ["https://example.com/"] and res.pages_fetched == 1


async def test_unreachable_homepage_is_reported(fast, limiter):
    resolver = FakeResolver(fail={"gone.example.com"})
    res = await crawl("https://gone.example.com/", make_fetcher(fast, MockWeb({}), resolver), limiter)
    assert list(res.links) == ["https://gone.example.com/"] and res.start_error and "gaierror" in res.start_error


async def test_homepage_redirecting_to_www_keeps_the_site_in_scope(fast, limiter):
    web = MockWeb({"example.com/": redirect("https://www.example.com/"),
                   "www.example.com/": html("/x", "https://example.com/y", "https://elsewhere.org/")})
    res = await crawl("https://example.com/", make_fetcher(fast, web), limiter, max_depth=1)
    assert {"https://www.example.com/x", "https://example.com/y"} <= set(res.links) and not any("elsewhere" in u for u in res.links)


async def test_relative_links_resolve_against_the_final_url_after_a_redirect(fast, limiter):
    web = MockWeb({"example.com/": redirect("/en/"), "example.com/en/": html("page")})
    res = await crawl("https://example.com/", make_fetcher(fast, web), limiter, max_depth=1)
    assert "https://example.com/en/page" in res.links


async def test_non_html_homepage_is_not_parsed(fast, limiter):
    web = MockWeb({"example.com/": Page(body='<a href="/x">x</a>', ctype="application/json")})
    res = await crawl("https://example.com/", make_fetcher(fast, web), limiter)
    assert list(res.links) == ["https://example.com/"]


async def test_cycles_do_not_loop(fast, limiter):
    web = MockWeb({"example.com/": html("/a"), "example.com/a": html("/", "/a", "/b"), "example.com/b": html("/a")})
    res = await crawl("https://example.com/", make_fetcher(fast, web), limiter, max_depth=10)
    assert sorted(web.calls) == ["example.com/", "example.com/a", "example.com/b"] and len(res.links) == 3


async def test_crawl_rejects_non_crawlable_start(fast, limiter):
    with pytest.raises(ValueError):
        await crawl("mailto:x@y.z", make_fetcher(fast, MockWeb({})), limiter)
