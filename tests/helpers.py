"""Test doubles: a fake web (httpx.MockTransport), a fake DNS resolver, a recording notifier."""
from __future__ import annotations

import asyncio
import socket
from dataclasses import dataclass, field

import httpx

from app.config import Settings
from app.safe_http import SafeFetcher
from app.ssrf import SSRFGuard

PUBLIC_IP = "93.184.216.34"


@dataclass
class Page:
    status: int = 200
    body: str = ""
    headers: dict = field(default_factory=dict)
    delay: float = 0.0
    exc: Exception | None = None
    ctype: str = "text/html; charset=utf-8"


def html(*hrefs: str, extra: str = "") -> Page:
    return Page(body="<html><body>" + "".join(f'<a href="{h}">link</a>' for h in hrefs) + extra + "</body></html>")


def redirect(to: str, status: int = 301) -> Page:
    return Page(status=status, headers={"Location": to}, ctype="text/plain")


class MockWeb:
    """Routes by Host header + path, because SafeFetcher pins the connection to the IP."""

    def __init__(self, pages: dict[str, Page | list[Page]]):
        self.pages = pages
        self.calls: list[str] = []
        self.requests: list[httpx.Request] = []
        self.inflight: dict[str, int] = {}
        self.max_inflight: dict[str, int] = {}
        self.max_total = 0
        self._total = 0

    def set(self, key: str, page: Page | list[Page]) -> None:
        self.pages[key] = page

    async def __call__(self, request: httpx.Request) -> httpx.Response:
        host = request.headers["host"]
        key = host + request.url.path + (f"?{request.url.query.decode()}" if request.url.query else "")
        self.calls.append(key)
        self.requests.append(request)
        self.inflight[host] = self.inflight.get(host, 0) + 1
        self._total += 1
        self.max_inflight[host] = max(self.max_inflight.get(host, 0), self.inflight[host])
        self.max_total = max(self.max_total, self._total)
        try:
            page = self.pages.get(key)
            if isinstance(page, list):                       # sequence of responses, last one repeats
                page = page.pop(0) if len(page) > 1 else page[0]
            if page is None:
                return httpx.Response(404, text="not found", headers={"content-type": "text/plain"})
            if page.delay:
                await asyncio.sleep(page.delay)
            if page.exc:
                raise page.exc
            return httpx.Response(page.status, text=page.body, headers={"content-type": page.ctype, **page.headers})
        finally:
            self.inflight[host] -= 1
            self._total -= 1


class FakeResolver:
    def __init__(self, table: dict[str, list[str]] | None = None, default: str = PUBLIC_IP, fail: set[str] | None = None):
        self.table, self.default, self.fail, self.calls = table or {}, default, fail or set(), []

    async def __call__(self, host: str, port: int) -> list[str]:
        self.calls.append(host)
        if host in self.fail:
            raise socket.gaierror(-2, "Name or service not known")
        return list(self.table.get(host, [self.default]))


def make_fetcher(settings: Settings, web: MockWeb, resolver: FakeResolver | None = None) -> SafeFetcher:
    return SafeFetcher(settings, guard=SSRFGuard(allow_private=settings.allow_private_hosts, resolver=resolver or FakeResolver()),
                       transport=httpx.MockTransport(web))


class RecordingNotifier:
    def __init__(self):
        self.calls: list[tuple] = []

    async def notify(self, site, broken) -> None:
        self.calls.append((site, list(broken)))
