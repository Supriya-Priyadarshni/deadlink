import asyncio
import socket

import httpx
import pytest

from app.safe_http import SafeFetcher, TooManyRedirects
from app.ssrf import BlockedURLError
from tests.helpers import FakeResolver, MockWeb, Page, PUBLIC_IP, html, make_fetcher, redirect


async def test_connection_is_pinned_to_the_validated_ip(fast):
    web = MockWeb({"example.com/": html()})
    resolver = FakeResolver()
    res = await make_fetcher(fast, web, resolver).fetch("https://example.com/")
    req = web.requests[0]
    assert req.url.host == PUBLIC_IP                      # connect to the checked address, never re-resolve
    assert req.headers["host"] == "example.com"           # virtual host preserved
    assert req.extensions["sni_hostname"] == "example.com"  # TLS name check still against the real host
    assert res.status_code == 200 and resolver.calls == ["example.com"]


async def test_http_request_has_no_sni_extension_and_keeps_explicit_port(fast):
    web = MockWeb({"example.com:8080/x": html()})
    await make_fetcher(fast, web).fetch("http://example.com:8080/x")
    assert "sni_hostname" not in web.requests[0].extensions
    assert web.requests[0].headers["host"] == "example.com:8080" and web.requests[0].url.port == 8080


async def test_dns_rebinding_cannot_change_the_target_mid_request(fast):
    class Rebinder(FakeResolver):
        async def __call__(self, host, port):
            self.calls.append(host)
            return ["93.184.216.34"] if len(self.calls) == 1 else ["127.0.0.1"]

    resolver = Rebinder()
    web = MockWeb({"evil.example.com/": html()})
    await make_fetcher(fast, web, resolver).fetch("http://evil.example.com/")
    assert len(resolver.calls) == 1 and web.requests[0].url.host == "93.184.216.34"


async def test_every_redirect_hop_is_resolved_and_checked(fast):
    web = MockWeb({"a.example.com/": redirect("https://b.example.com/x"), "b.example.com/x": redirect("/final", 302),
                   "b.example.com/final": html()})
    resolver = FakeResolver()
    res = await make_fetcher(fast, web, resolver).fetch("http://a.example.com/")
    assert resolver.calls == ["a.example.com", "b.example.com", "b.example.com"]
    assert res.status_code == 200 and res.first_status == 301 and len(res.redirects) == 2
    assert res.url == "https://b.example.com/final"


@pytest.mark.parametrize("target", [
    "http://169.254.169.254/latest/meta-data/", "http://127.0.0.1:8080/admin", "http://[::1]/", "http://internal.example.com/",
    "ftp://example.com/file", "http://user:pw@example.com/",
])
async def test_redirect_to_internal_or_odd_target_is_blocked(fast, target):
    web = MockWeb({"public.example.com/": redirect(target)})
    resolver = FakeResolver({"internal.example.com": ["10.0.0.9"]})
    with pytest.raises(BlockedURLError):
        await make_fetcher(fast, web, resolver).fetch("http://public.example.com/")
    assert len(web.requests) == 1                          # the private hop was never requested


async def test_redirect_loop_is_cut_off(fast):
    web = MockWeb({"loop.example.com/": redirect("/")})
    with pytest.raises(TooManyRedirects):
        await make_fetcher(fast, web).fetch("http://loop.example.com/")
    assert len(web.requests) == fast.max_redirects + 1


async def test_body_is_only_read_when_asked_and_capped(fast):
    web = MockWeb({"example.com/big": Page(body="x" * 10_000), "example.com/small": Page(body="hello")})
    f = make_fetcher(fast, web)
    assert (await f.fetch("http://example.com/small")).body == b""
    assert len((await f.fetch("http://example.com/big", max_body=1000)).body) == 1000
    assert (await f.fetch("http://example.com/small", max_body=1000)).body == b"hello"


async def test_total_timeout_caps_slow_servers(fast):
    from dataclasses import replace
    s = replace(fast, total_timeout_seconds=0.2, request_timeout_seconds=5.0)
    web = MockWeb({"slow.example.com/": Page(delay=2.0)})
    with pytest.raises(asyncio.TimeoutError):
        await make_fetcher(s, web).fetch("http://slow.example.com/")


async def test_env_proxies_are_ignored(monkeypatch, fast):
    monkeypatch.setenv("HTTP_PROXY", "http://proxy.invalid:3128")
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.invalid:3128")
    f = SafeFetcher(fast)
    assert f.client._trust_env is False
    await f.aclose()
