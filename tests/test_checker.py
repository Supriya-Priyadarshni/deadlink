import asyncio
import socket

import httpx
import pytest

from app.checker import check_links, check_url
from app.limits import HostLimiter
from tests.helpers import FakeResolver, MockWeb, Page, html, make_fetcher, redirect


async def run(fast, pages, url, resolver=None, **kw):
    web = MockWeb(pages)
    out = await check_url(make_fetcher(fast, web, resolver), url, retries=kw.pop("retries", 0), backoff=0)
    return out, web


async def test_ok(fast):
    out, _ = await run(fast, {"example.com/": html()}, "https://example.com/")
    assert (out.result, out.status_code, out.error_detail) == ("ok", 200, None)
    assert out.response_ms is not None and out.checked_at is not None


@pytest.mark.parametrize("status", [400, 401, 403, 404, 410, 429, 500, 502, 503])
async def test_http_errors_are_broken(fast, status):
    out, _ = await run(fast, {"example.com/x": Page(status=status)}, "https://example.com/x")
    assert (out.result, out.status_code) == ("broken", status)


async def test_redirect_to_a_working_page_is_classed_redirect(fast):
    out, _ = await run(fast, {"example.com/old": redirect("/new", 301), "example.com/new": html()}, "https://example.com/old")
    assert out.result == "redirect" and out.status_code == 301
    assert "https://example.com/new" in out.error_detail and "1 redirect" in out.error_detail


async def test_redirect_chain_ending_in_404_is_broken_and_says_where(fast):
    out, _ = await run(fast, {"example.com/old": redirect("/gone", 302)}, "https://example.com/old")
    assert out.result == "broken" and out.status_code == 404 and "after 1 redirect(s)" in out.error_detail


async def test_redirect_loop_is_an_error(fast):
    out, _ = await run(fast, {"example.com/a": redirect("/a")}, "https://example.com/a")
    assert out.result == "error" and "redirects" in out.error_detail


async def test_timeout(fast):
    out, _ = await run(fast, {"example.com/": Page(exc=httpx.ReadTimeout("slow"))}, "https://example.com/")
    assert out.result == "timeout" and out.status_code is None and "no response" in out.error_detail


async def test_wall_clock_timeout(fast):
    from dataclasses import replace
    s = replace(fast, total_timeout_seconds=0.2)
    out, _ = await run(s, {"example.com/": Page(delay=2)}, "https://example.com/")
    assert out.result == "timeout"


async def test_connection_error(fast):
    out, _ = await run(fast, {"example.com/": Page(exc=httpx.ConnectError("refused"))}, "https://example.com/")
    assert out.result == "error" and "ConnectError" in out.error_detail


async def test_dns_failure(fast):
    out, _ = await run(fast, {}, "https://nxdomain.example.com/", resolver=FakeResolver(fail={"nxdomain.example.com"}))
    assert out.result == "error" and out.error_detail == "DNS lookup failed"


async def test_private_target_is_an_error_that_never_connects(fast):
    web = MockWeb({})
    out = await check_url(make_fetcher(fast, web, FakeResolver({"intranet.example.com": ["10.0.0.1"]})), "http://intranet.example.com/", retries=2, backoff=0)
    assert out.result == "error" and out.error_detail.startswith("blocked:") and web.calls == []   # not retried either


async def test_retry_recovers_from_a_blip(fast):
    out, web = await run(fast, {"example.com/": [Page(status=503), Page(status=200)]}, "https://example.com/", retries=1)
    assert out.result == "ok" and len(web.calls) == 2


async def test_retry_covers_timeouts_and_gives_up_after_the_budget(fast):
    out, web = await run(fast, {"example.com/": Page(exc=httpx.ConnectTimeout("t"))}, "https://example.com/", retries=2)
    assert out.result == "timeout" and len(web.calls) == 3


async def test_4xx_is_not_retried(fast):
    out, web = await run(fast, {"example.com/": Page(status=404)}, "https://example.com/", retries=3)
    assert out.result == "broken" and len(web.calls) == 1


async def test_per_host_concurrency_limit(fast):
    pages = {f"slow.example.com/{i}": Page(delay=0.05) for i in range(20)}
    web = MockWeb(pages)
    limiter = HostLimiter(per_host=3, global_limit=50)
    res = await check_links([(i, f"https://slow.example.com/{i}") for i in range(20)], make_fetcher(fast, web), limiter, retries=0)
    assert len(res) == 20 and all(o.result == "ok" for _, o in res)
    assert web.max_inflight["slow.example.com"] == 3


async def test_different_hosts_run_in_parallel_but_respect_the_global_limit(fast):
    pages = {f"h{h}.example.com/{i}": Page(delay=0.05) for h in range(4) for i in range(6)}
    web = MockWeb(pages)
    limiter = HostLimiter(per_host=2, global_limit=5)
    await check_links([(h * 10 + i, f"https://h{h}.example.com/{i}") for h in range(4) for i in range(6)], make_fetcher(fast, web), limiter, retries=0)
    assert all(v <= 2 for v in web.max_inflight.values())
    assert 3 <= web.max_total <= 5                      # more than one host at once, never past the global cap


async def test_one_slow_host_does_not_block_the_others(fast):
    pages = {f"slow.example.com/{i}": Page(delay=0.3) for i in range(4)}
    pages["fast.example.com/"] = Page()
    web = MockWeb(pages)
    limiter = HostLimiter(per_host=1, global_limit=10)
    loop = asyncio.get_running_loop()
    t0 = loop.time()
    done = {}

    async def timed():
        r = await check_links([(99, "https://fast.example.com/")], make_fetcher(fast, web), limiter, retries=0)
        done["fast"] = loop.time() - t0
        return r

    await asyncio.gather(check_links([(i, f"https://slow.example.com/{i}") for i in range(4)], make_fetcher(fast, web), limiter, retries=0), timed())
    assert done["fast"] < 0.25                           # the slow host's queue (4 x 0.3 s) did not hold it up
