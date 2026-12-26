"""HTTP fetching with the SSRF guard applied to every hop and the connection pinned to the checked IP."""
from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass, field

import httpx

from .config import Settings
from .ssrf import SSRFGuard

REDIRECT_CODES = (301, 302, 303, 307, 308)


class TooManyRedirects(Exception):
    pass


@dataclass
class FetchResult:
    url: str                       # final URL after redirects
    status_code: int               # final status
    first_status: int              # status of the first response (the redirect code, if any)
    headers: httpx.Headers
    body: bytes = b""
    redirects: list[tuple[int, str]] = field(default_factory=list)   # (status, target url) per hop
    elapsed_ms: int = 0


class SafeFetcher:
    def __init__(self, settings: Settings, guard: SSRFGuard | None = None, transport: httpx.AsyncBaseTransport | None = None):
        self.settings = settings
        self.guard = guard or SSRFGuard(allow_private=settings.allow_private_hosts)
        self.client = httpx.AsyncClient(
            timeout=httpx.Timeout(settings.request_timeout_seconds),
            follow_redirects=False,                       # we follow manually so every hop is re-checked
            headers={"User-Agent": settings.user_agent, "Accept": "text/html,application/xhtml+xml,*/*;q=0.8"},
            transport=transport,
            trust_env=False,                              # never route through env proxies (would bypass the pin)
            # No keep-alive: connections are pinned to an IP, and reusing one across hostnames
            # that share an IP would skip the per-host TLS name check.
            limits=httpx.Limits(max_keepalive_connections=0, max_connections=200),
        )

    async def aclose(self) -> None:
        await self.client.aclose()

    def _pinned_request(self, u: httpx.URL, ip: str) -> httpx.Request:
        host = u.host
        host_header = host + (f":{u.port}" if u.port else "")
        extensions = {"sni_hostname": host} if u.scheme == "https" else {}
        return self.client.build_request("GET", u.copy_with(host=ip, fragment=None),
                                         headers={"Host": host_header}, extensions=extensions)

    async def fetch(self, url: str, *, max_body: int = 0) -> FetchResult:
        """GET ``url``, following redirects manually. Raises BlockedURLError, TooManyRedirects,
        httpx.HTTPError / TimeoutError, socket.gaierror."""
        started = time.perf_counter()
        async with asyncio.timeout(self.settings.total_timeout_seconds):
            return await self._fetch(url, max_body, started)

    async def _fetch(self, url: str, max_body: int, started: float) -> FetchResult:
        redirects: list[tuple[int, str]] = []
        first_status: int | None = None
        current = url
        for _ in range(self.settings.max_redirects + 1):
            u, ips = await self.guard.resolve(current)       # re-checked on every hop
            resp: httpx.Response | None = None
            last_exc: Exception | None = None
            for ip in ips[:2]:                                # second address only if the first refuses the connection
                try:
                    resp = await self.client.send(self._pinned_request(u, ip), stream=True)
                    break
                except httpx.ConnectError as e:
                    last_exc = e
            if resp is None:
                assert last_exc is not None
                raise last_exc
            try:
                status = resp.status_code
                if first_status is None:
                    first_status = status
                location = resp.headers.get("location")
                if status in REDIRECT_CODES and location:
                    current = str(u.join(location))
                    redirects.append((status, current))
                    continue
                body = b""
                if max_body > 0:
                    chunks, size = [], 0
                    async for chunk in resp.aiter_bytes():
                        chunks.append(chunk)
                        size += len(chunk)
                        if size >= max_body:
                            break
                    body = b"".join(chunks)[:max_body]
                return FetchResult(url=str(u), status_code=status, first_status=first_status, headers=resp.headers,
                                   body=body, redirects=redirects,
                                   elapsed_ms=int((time.perf_counter() - started) * 1000))
            finally:
                await resp.aclose()
        raise TooManyRedirects(f"more than {self.settings.max_redirects} redirects")
