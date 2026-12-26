"""Alerting: detect ok -> broken transitions and email a digest."""
from __future__ import annotations

import asyncio
import html
import logging
import smtplib
import ssl
from dataclasses import dataclass
from email.message import EmailMessage
from typing import Protocol

from .config import Settings
from .models import BAD, GOOD

log = logging.getLogger("deadlink.alerts")
MAX_LINKS_IN_EMAIL = 50


@dataclass
class SiteSnapshot:
    id: int
    url: str
    name: str


@dataclass
class NewlyBroken:
    link_id: int
    url: str
    source_page: str | None
    result: str
    status_code: int | None
    error_detail: str | None
    previous_result: str | None


def find_newly_broken(previous: dict[int, str], current: list[tuple[int, str, str | None, "object"]], has_history: bool) -> list[NewlyBroken]:
    """Which links just stopped working?

    ``previous``: link_id -> latest result BEFORE this run. ``current``: (link_id, url, source_page, outcome).
    A link is newly broken when it was ok/redirect and is now broken/timeout/error. A link seen for the first
    time that is already broken counts too, unless this is the site's very first check run (registering a site
    with 20 existing dead links must not send a flood: they show up on the dashboard).
    A link that was already broken is not re-alerted.
    """
    out = []
    for link_id, url, source, outcome in current:
        if outcome.result not in BAD:
            continue
        prev = previous.get(link_id)
        if prev in GOOD or (prev is None and has_history):
            out.append(NewlyBroken(link_id, url, source, outcome.result, outcome.status_code, outcome.error_detail, prev))
    return out


class Notifier(Protocol):
    async def notify(self, site: SiteSnapshot, broken: list[NewlyBroken]) -> None: ...


class NullNotifier:
    async def notify(self, site: SiteSnapshot, broken: list[NewlyBroken]) -> None:
        log.info("alert (no notifier configured): %d newly broken link(s) on %s", len(broken), site.name)


def _clean_header(value: str) -> str:
    return " ".join(value.replace("\r", " ").replace("\n", " ").split())


def _what(b: NewlyBroken) -> str:
    return f"HTTP {b.status_code}" if b.status_code else b.result


def build_message(settings: Settings, site: SiteSnapshot, broken: list[NewlyBroken]) -> EmailMessage:
    n = len(broken)
    shown = broken[:MAX_LINKS_IN_EMAIL]
    dash = f"{settings.base_url}/sites/{site.id}"
    msg = EmailMessage()
    msg["Subject"] = _clean_header(f"[DeadLink] {n} newly broken link{'s' if n != 1 else ''} on {site.name}")
    msg["From"] = settings.smtp_from
    msg["To"] = ", ".join(settings.alert_emails)

    lines = [f"{n} link(s) on {site.name} ({site.url}) stopped working since the last check:", ""]
    for b in shown:
        lines.append(f"- {b.url}  [{_what(b)}]" + (f"  found on {b.source_page}" if b.source_page else "")
                     + (f"  ({b.error_detail})" if b.error_detail else ""))
    if n > len(shown):
        lines.append(f"... and {n - len(shown)} more")
    lines += ["", f"Dashboard: {dash}"]
    msg.set_content("\n".join(lines))

    rows = "".join(
        f"<tr><td><a href=\"{html.escape(b.url, quote=True)}\">{html.escape(b.url)}</a></td>"
        f"<td>{html.escape(_what(b))}</td><td>{html.escape(b.source_page or '')}</td>"
        f"<td>{html.escape(b.error_detail or '')}</td></tr>" for b in shown)
    more = f"<p>... and {n - len(shown)} more</p>" if n > len(shown) else ""
    msg.add_alternative(
        f"<p><b>{n}</b> link(s) on <b>{html.escape(site.name)}</b> ({html.escape(site.url)}) stopped working since the last check.</p>"
        f"<table border=\"1\" cellpadding=\"6\" cellspacing=\"0\"><tr><th>Link</th><th>Result</th><th>Found on</th><th>Detail</th></tr>{rows}</table>"
        f"{more}<p><a href=\"{html.escape(dash, quote=True)}\">Open the dashboard</a></p>", subtype="html")
    return msg


class EmailNotifier:
    def __init__(self, settings: Settings):
        self.settings = settings

    @property
    def enabled(self) -> bool:
        return bool(self.settings.smtp_host and self.settings.alert_emails)

    def _send(self, msg: EmailMessage) -> None:
        s = self.settings
        if s.smtp_security == "ssl":
            server: smtplib.SMTP = smtplib.SMTP_SSL(s.smtp_host, s.smtp_port, timeout=15, context=ssl.create_default_context())
        else:
            server = smtplib.SMTP(s.smtp_host, s.smtp_port, timeout=15)
        with server:
            if s.smtp_security == "starttls":
                server.starttls(context=ssl.create_default_context())
            if s.smtp_user:
                server.login(s.smtp_user, s.smtp_password)
            server.send_message(msg)

    async def notify(self, site: SiteSnapshot, broken: list[NewlyBroken]) -> None:
        if not broken:
            return
        if not self.enabled:
            log.info("alerts disabled (set SMTP_HOST and ALERT_EMAILS): %d newly broken on %s", len(broken), site.name)
            return
        try:
            await asyncio.to_thread(self._send, build_message(self.settings, site, broken))
            log.info("alert email sent for %s: %d newly broken link(s)", site.name, len(broken))
        except Exception:      # an email problem must never break the check run
            log.exception("failed to send alert email for %s", site.name)
