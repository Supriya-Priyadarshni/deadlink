"""Settings, read from environment variables (see .env.example)."""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from functools import lru_cache


def _bool(name: str, default: bool) -> bool:
    v = os.environ.get(name)
    return default if v is None else v.strip().lower() in ("1", "true", "yes", "on")


def _int(name: str, default: int) -> int:
    v = os.environ.get(name)
    return default if v is None or v.strip() == "" else int(v)


def _float(name: str, default: float) -> float:
    v = os.environ.get(name)
    return default if v is None or v.strip() == "" else float(v)


@dataclass(frozen=True)
class Settings:
    database_url: str = "postgresql+psycopg://deadlink:deadlink@localhost:5432/deadlink"
    base_url: str = "http://localhost:8000"          # used in alert emails

    # crawler
    crawl_max_depth: int = 2
    crawl_max_pages: int = 100                       # pages fetched per crawl
    max_links_per_site: int = 1000                   # links stored per site
    max_body_bytes: int = 2_000_000                  # HTML read cap per page

    # checker / HTTP
    request_timeout_seconds: float = 10.0            # connect/read timeout per request phase
    total_timeout_seconds: float = 30.0              # wall-clock cap for one URL incl. redirects
    max_redirects: int = 5
    per_host_concurrency: int = 5                    # politeness: simultaneous requests per host
    global_concurrency: int = 20
    check_retries: int = 1                           # retry timeouts / errors / 5xx once
    retry_backoff_seconds: float = 0.5
    user_agent: str = "DeadLinkBot/1.0 (link checker)"
    allow_private_hosts: bool = False                # SSRF guard override: dev/tests ONLY

    # scheduler
    scheduler_enabled: bool = True
    recrawl_hours: int = 24
    min_interval_minutes: int = 5
    max_sites: int = 100
    retention_days: int = 90                         # prune check history older than this (0 = keep forever)

    # email alerts (disabled when smtp_host is empty)
    smtp_host: str = ""
    smtp_port: int = 587
    smtp_user: str = ""
    smtp_password: str = ""
    smtp_security: str = "starttls"                  # none | starttls | ssl
    smtp_from: str = "deadlink@localhost"
    alert_emails: tuple[str, ...] = field(default_factory=tuple)

    @classmethod
    def from_env(cls) -> "Settings":
        d = cls()
        emails = tuple(e.strip() for e in os.environ.get("ALERT_EMAILS", "").split(",") if e.strip())
        return cls(
            database_url=os.environ.get("DATABASE_URL", d.database_url),
            base_url=os.environ.get("BASE_URL", d.base_url).rstrip("/"),
            crawl_max_depth=_int("CRAWL_MAX_DEPTH", d.crawl_max_depth),
            crawl_max_pages=_int("CRAWL_MAX_PAGES", d.crawl_max_pages),
            max_links_per_site=_int("MAX_LINKS_PER_SITE", d.max_links_per_site),
            max_body_bytes=_int("MAX_BODY_BYTES", d.max_body_bytes),
            request_timeout_seconds=_float("REQUEST_TIMEOUT_SECONDS", d.request_timeout_seconds),
            total_timeout_seconds=_float("TOTAL_TIMEOUT_SECONDS", d.total_timeout_seconds),
            max_redirects=_int("MAX_REDIRECTS", d.max_redirects),
            per_host_concurrency=_int("PER_HOST_CONCURRENCY", d.per_host_concurrency),
            global_concurrency=_int("GLOBAL_CONCURRENCY", d.global_concurrency),
            check_retries=_int("CHECK_RETRIES", d.check_retries),
            retry_backoff_seconds=_float("RETRY_BACKOFF_SECONDS", d.retry_backoff_seconds),
            user_agent=os.environ.get("USER_AGENT", d.user_agent),
            allow_private_hosts=_bool("ALLOW_PRIVATE_HOSTS", d.allow_private_hosts),
            scheduler_enabled=_bool("SCHEDULER_ENABLED", d.scheduler_enabled),
            recrawl_hours=_int("RECRAWL_HOURS", d.recrawl_hours),
            min_interval_minutes=_int("MIN_INTERVAL_MINUTES", d.min_interval_minutes),
            max_sites=_int("MAX_SITES", d.max_sites),
            retention_days=_int("RETENTION_DAYS", d.retention_days),
            smtp_host=os.environ.get("SMTP_HOST", ""),
            smtp_port=_int("SMTP_PORT", d.smtp_port),
            smtp_user=os.environ.get("SMTP_USER", ""),
            smtp_password=os.environ.get("SMTP_PASSWORD", ""),
            smtp_security=os.environ.get("SMTP_SECURITY", d.smtp_security).lower(),
            smtp_from=os.environ.get("SMTP_FROM", d.smtp_from),
            alert_emails=emails,
        )


@lru_cache
def get_settings() -> Settings:
    return Settings.from_env()
