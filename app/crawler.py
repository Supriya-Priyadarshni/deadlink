"""Crawl a site's internal links: fetch page -> parse <a href> -> absolutize + normalize -> same-domain only."""
from __future__ import annotations

import asyncio
import ipaddress
import logging
import re
from dataclasses import dataclass, field
from urllib.parse import quote, urljoin, urlsplit, urlunsplit

from bs4 import BeautifulSoup

from .limits import HostLimiter
from .safe_http import SafeFetcher
from .ssrf import BlockedURLError

log = logging.getLogger("deadlink.crawler")

_NON_NAV_SCHEMES = ("mailto:", "tel:", "javascript:", "data:", "sms:", "ftp:", "file:", "about:", "blob:", "whatsapp:")
_NOT_HTML_EXT = {".pdf", ".jpg", ".jpeg", ".png", ".gif", ".webp", ".svg", ".ico", ".css", ".js", ".json", ".xml",
                 ".zip", ".gz", ".tar", ".rar", ".7z", ".mp3", ".mp4", ".mov", ".avi", ".woff", ".woff2", ".ttf",
                 ".doc", ".docx", ".xls", ".xlsx", ".ppt", ".pptx", ".csv", ".exe", ".dmg", ".iso"}
MAX_URL_LENGTH = 2000
_HOST_RE = re.compile(r"[a-z0-9_]([a-z0-9_.-]*[a-z0-9_])?")


def normalize_url(raw: str, base: str | None = None) -> str | None:
    """Absolute, canonical http(s) URL, or None if it is not a navigable web link."""
    raw = (raw or "").strip()
    if not raw or raw.startswith("#") or raw.lower().startswith(_NON_NAV_SCHEMES):
        return None
    try:
        joined = urljoin(base, raw) if base else raw
        parts = urlsplit(joined)
        port = parts.port
    except ValueError:
        return None
    scheme = parts.scheme.lower()
    host = (parts.hostname or "").lower().rstrip(".")
    if scheme not in ("http", "https") or not host:
        return None
    try:
        host = host.encode("idna").decode("ascii")
    except UnicodeError:
        return None
    if ":" in host:
        try:
            ipaddress.IPv6Address(host)
        except ValueError:
            return None
    elif not _HOST_RE.fullmatch(host):                       # rejects spaces, '%', quotes, ... in host names
        return None
    netloc = f"[{host}]" if ":" in host else host
    if port and not ((scheme == "http" and port == 80) or (scheme == "https" and port == 443)):
        netloc += f":{port}"
    path = quote(parts.path or "/", safe="/%:@!$&'()*+,;=-._~")
    out = urlunsplit((scheme, netloc, path, parts.query, ""))     # fragment dropped, credentials dropped
    return out if len(out) <= MAX_URL_LENGTH else None


def _host_key(host: str) -> str:
    host = host.lower()
    return host[4:] if host.startswith("www.") else host


def same_site(url: str, allowed_hosts: set[str]) -> bool:
    """Same domain, treating example.com and www.example.com as the same site (other subdomains are not)."""
    host = urlsplit(url).hostname or ""
    return _host_key(host) in allowed_hosts


def extract_links(html: bytes | str, base_url: str) -> list[str]:
    """Normalized, de-duplicated targets of every <a href> (honours <base href>)."""
    soup = BeautifulSoup(html, "html.parser")
    base = base_url
    tag = soup.find("base", href=True)
    if tag:
        base = urljoin(base_url, tag["href"])
    seen: dict[str, None] = {}
    for a in soup.find_all("a", href=True):
        url = normalize_url(a["href"], base)
        if url:
            seen.setdefault(url, None)
    return list(seen)


def looks_like_html_url(url: str) -> bool:
    path = urlsplit(url).path.lower()
    dot = path.rfind(".")
    return dot == -1 or path[dot:] not in _NOT_HTML_EXT


def _is_html(content_type: str, body: bytes) -> bool:
    """Trust the Content-Type; only sniff the body when the server sent none."""
    ctype = content_type.lower()
    if ctype:
        return "html" in ctype
    return body.lstrip()[:1] == b"<"


@dataclass
class CrawlResult:
    links: dict[str, str | None] = field(default_factory=dict)   # url -> source_page (page it was first seen on)
    pages_fetched: int = 0
    pages_failed: int = 0
    truncated: bool = False                                       # hit max_pages or max_links
    start_error: str | None = None                                # homepage could not be fetched


async def crawl(start_url: str, fetcher: SafeFetcher, limiter: HostLimiter, *, max_depth: int = 2,
                max_pages: int = 100, max_links: int = 1000, max_body: int = 2_000_000) -> CrawlResult:
    """Breadth-first crawl. The start URL is always recorded, even if it is down: that is what gets monitored."""
    start = normalize_url(start_url)
    if start is None:
        raise ValueError(f"not a crawlable URL: {start_url!r}")
    result = CrawlResult(links={start: None})
    allowed = {_host_key(urlsplit(start).hostname or "")}
    fetched: set[str] = set()
    level = [start]

    async def fetch_page(url: str):
        host = urlsplit(url).hostname or ""
        async with limiter.slot(host):
            try:
                return await fetcher.fetch(url, max_body=max_body)
            except (BlockedURLError, OSError, asyncio.TimeoutError) as e:
                return e
            except Exception as e:  # httpx errors, redirect loops...
                return e

    for depth in range(max_depth + 1):
        batch = [u for u in level if u not in fetched and looks_like_html_url(u)]
        room = max_pages - result.pages_fetched - result.pages_failed
        if len(batch) > room:
            batch, result.truncated = batch[: max(room, 0)], True
        if not batch:
            break
        fetched.update(batch)
        responses = await asyncio.gather(*(fetch_page(u) for u in batch))
        next_level: list[str] = []
        for page_url, resp in zip(batch, responses):
            if isinstance(resp, Exception):
                result.pages_failed += 1
                if depth == 0 and page_url == start:
                    result.start_error = f"{type(resp).__name__}: {resp}"[:300]
                log.info("crawl: could not fetch %s (%s)", page_url, type(resp).__name__)
                continue
            result.pages_fetched += 1
            if depth == 0 and page_url == start:                 # homepage redirected to another host (e.g. -> www)
                allowed.add(_host_key(urlsplit(resp.url).hostname or ""))
            if not (200 <= resp.status_code < 300) or not _is_html(resp.headers.get("content-type", ""), resp.body):
                continue
            for link in extract_links(resp.body, resp.url):
                if not same_site(link, allowed):
                    continue
                if link not in result.links:
                    if len(result.links) >= max_links:
                        result.truncated = True
                        continue
                    result.links[link] = page_url
                    next_level.append(link)
        level = next_level
    return result
