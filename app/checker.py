"""Check one URL (async GET + timeout) and classify it: ok | redirect | broken | timeout | error."""
from __future__ import annotations

import asyncio
import socket
from dataclasses import dataclass
from datetime import datetime, timezone
from urllib.parse import urlsplit

import httpx

from .limits import HostLimiter
from .safe_http import FetchResult, SafeFetcher, TooManyRedirects
from .ssrf import BlockedURLError


@dataclass
class CheckOutcome:
    result: str
    status_code: int | None = None
    response_ms: int | None = None
    error_detail: str | None = None
    retryable: bool = False
    checked_at: datetime | None = None


def classify(res: FetchResult) -> CheckOutcome:
    status = res.status_code
    hops = len(res.redirects)
    if 200 <= status < 300:
        if hops:
            return CheckOutcome("redirect", res.first_status, res.elapsed_ms,
                                f"{res.first_status} -> {res.url} ({hops} redirect{'s' if hops != 1 else ''})")
        return CheckOutcome("ok", status, res.elapsed_ms)
    if 300 <= status < 400:
        return CheckOutcome("error", status, res.elapsed_ms, f"{status} response without a usable Location header")
    detail = f"after {hops} redirect(s) to {res.url}" if hops else None
    return CheckOutcome("broken", status, res.elapsed_ms, detail, retryable=status >= 500)


def _short(e: Exception) -> str:
    return f"{type(e).__name__}: {e}"[:300]


async def _once(fetcher: SafeFetcher, url: str) -> CheckOutcome:
    try:
        return classify(await fetcher.fetch(url))
    except (httpx.TimeoutException, asyncio.TimeoutError):
        return CheckOutcome("timeout", None, None, f"no response within {fetcher.settings.request_timeout_seconds:g}s", retryable=True)
    except BlockedURLError as e:
        return CheckOutcome("error", None, None, f"blocked: {e}")
    except TooManyRedirects as e:
        return CheckOutcome("error", None, None, str(e))
    except socket.gaierror:
        return CheckOutcome("error", None, None, "DNS lookup failed", retryable=True)
    except httpx.HTTPError as e:
        return CheckOutcome("error", None, None, _short(e), retryable=True)
    except OSError as e:
        return CheckOutcome("error", None, None, _short(e), retryable=True)


async def check_url(fetcher: SafeFetcher, url: str, *, retries: int = 1, backoff: float = 0.5) -> CheckOutcome:
    """Retry timeouts, network errors and 5xx once so a blip does not trigger an alert."""
    outcome = await _once(fetcher, url)
    for attempt in range(retries):
        if not outcome.retryable:
            break
        await asyncio.sleep(backoff * (attempt + 1))
        outcome = await _once(fetcher, url)
    outcome.checked_at = datetime.now(timezone.utc)
    return outcome


async def check_links(links: list[tuple[int, str]], fetcher: SafeFetcher, limiter: HostLimiter, *,
                      retries: int = 1, backoff: float = 0.5) -> list[tuple[int, CheckOutcome]]:
    """Check many links concurrently, never exceeding the per-host / global limits."""

    async def one(link_id: int, url: str) -> tuple[int, CheckOutcome]:
        async with limiter.slot(urlsplit(url).hostname or ""):
            return link_id, await check_url(fetcher, url, retries=retries, backoff=backoff)

    return list(await asyncio.gather(*(one(i, u) for i, u in links)))
