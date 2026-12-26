import smtplib
from dataclasses import replace
from types import SimpleNamespace

import pytest

from app.alerts import MAX_LINKS_IN_EMAIL, EmailNotifier, NewlyBroken, SiteSnapshot, build_message, find_newly_broken

SITE = SiteSnapshot(1, "https://example.com/", "Example")


def outcome(result, status=None, detail=None):
    return SimpleNamespace(result=result, status_code=status, error_detail=detail)


def cur(link_id, result, **kw):
    return (link_id, f"https://example.com/{link_id}", "https://example.com/", outcome(result, **kw))


@pytest.mark.parametrize("prev,now,expected", [
    ("ok", "broken", True), ("ok", "timeout", True), ("ok", "error", True), ("redirect", "broken", True),
    ("broken", "broken", False), ("timeout", "broken", False), ("error", "error", False),     # already down: no repeat
    ("broken", "ok", False), ("ok", "ok", False), ("ok", "redirect", False), ("redirect", "ok", False),
])
def test_transitions(prev, now, expected):
    assert bool(find_newly_broken({1: prev}, [cur(1, now)], has_history=True)) is expected


def test_first_ever_run_does_not_flood_with_existing_dead_links():
    assert find_newly_broken({}, [cur(1, "broken"), cur(2, "ok")], has_history=False) == []


def test_new_broken_link_on_a_later_run_is_reported():
    out = find_newly_broken({1: "ok"}, [cur(1, "ok"), cur(2, "broken", status=404)], has_history=True)
    assert [(b.link_id, b.previous_result, b.status_code) for b in out] == [(2, None, 404)]


def test_only_the_changed_links_are_reported():
    prev = {1: "ok", 2: "ok", 3: "broken", 4: "ok"}
    out = find_newly_broken(prev, [cur(1, "broken"), cur(2, "ok"), cur(3, "broken"), cur(4, "timeout")], True)
    assert sorted(b.link_id for b in out) == [1, 4]


def broken(n, **kw):
    return NewlyBroken(n, f"https://example.com/p{n}", "https://example.com/", "broken", 404, kw.get("detail"), "ok")


def test_message_content(settings):
    s = replace(settings, alert_emails=("a@example.com", "b@example.com"), smtp_from="deadlink@example.com", base_url="https://dl.example.com")
    msg = build_message(s, SITE, [broken(1), broken(2)])
    assert msg["Subject"] == "[DeadLink] 2 newly broken links on Example"
    assert msg["To"] == "a@example.com, b@example.com" and msg["From"] == "deadlink@example.com"
    text = msg.get_body(("plain",)).get_content()
    assert "https://example.com/p1  [HTTP 404]" in text and "https://dl.example.com/sites/1" in text
    assert msg.get_body(("html",)) is not None


def test_singular_subject(settings):
    assert "1 newly broken link on" in build_message(replace(settings, alert_emails=("a@b.c",)), SITE, [broken(1)])["Subject"]


def test_header_injection_in_site_name_is_neutralised(settings):
    evil = SiteSnapshot(1, "https://e.com/", "Site\r\nBcc: attacker@evil.com")
    msg = build_message(replace(settings, alert_emails=("a@b.c",)), evil, [broken(1)])
    assert "\n" not in msg["Subject"] and msg["Bcc"] is None


def test_html_part_escapes_untrusted_data(settings):
    b = NewlyBroken(1, 'https://example.com/"><script>alert(1)</script>', "https://example.com/<b>", "error", None, "<img src=x onerror=alert(1)>", "ok")
    html_part = build_message(replace(settings, alert_emails=("a@b.c",)), SiteSnapshot(1, "https://e.com", "<i>x</i>"), [b]).get_body(("html",)).get_content()
    assert "<script>" not in html_part and "<img" not in html_part and "&lt;script&gt;" in html_part


def test_long_lists_are_truncated(settings):
    msg = build_message(replace(settings, alert_emails=("a@b.c",)), SITE, [broken(i) for i in range(MAX_LINKS_IN_EMAIL + 25)])
    text = msg.get_body(("plain",)).get_content()
    assert "and 25 more" in text and text.count("https://example.com/p") == MAX_LINKS_IN_EMAIL
    assert f"{MAX_LINKS_IN_EMAIL + 25} newly broken" in msg["Subject"]


class FakeSMTP:
    instances: list = []

    def __init__(self, host, port, timeout=None, context=None):
        self.host, self.port, self.sent, self.calls = host, port, [], []
        FakeSMTP.instances.append(self)

    def __enter__(self): return self
    def __exit__(self, *a): return False
    def starttls(self, context=None): self.calls.append("starttls")
    def login(self, u, p): self.calls.append(("login", u))
    def send_message(self, msg): self.sent.append(msg)


@pytest.fixture()
def fake_smtp(monkeypatch):
    FakeSMTP.instances = []
    monkeypatch.setattr(smtplib, "SMTP", FakeSMTP)
    monkeypatch.setattr(smtplib, "SMTP_SSL", FakeSMTP)
    return FakeSMTP


async def test_email_is_sent_with_starttls_and_login(settings, fake_smtp):
    s = replace(settings, smtp_host="smtp.example.com", smtp_port=587, smtp_user="u", smtp_password="p", smtp_security="starttls", alert_emails=("a@b.c",))
    await EmailNotifier(s).notify(SITE, [broken(1)])
    inst = fake_smtp.instances[0]
    assert inst.host == "smtp.example.com" and inst.port == 587 and inst.calls == ["starttls", ("login", "u")] and len(inst.sent) == 1


async def test_plain_smtp_without_tls_or_login(settings, fake_smtp):
    s = replace(settings, smtp_host="mailpit", smtp_port=1025, smtp_security="none", alert_emails=("a@b.c",))
    await EmailNotifier(s).notify(SITE, [broken(1)])
    assert fake_smtp.instances[0].calls == [] and len(fake_smtp.instances[0].sent) == 1


async def test_nothing_is_sent_when_email_is_not_configured(settings, fake_smtp):
    await EmailNotifier(settings).notify(SITE, [broken(1)])                       # no SMTP_HOST / ALERT_EMAILS
    await EmailNotifier(replace(settings, smtp_host="x")).notify(SITE, [broken(1)])   # no recipients
    assert fake_smtp.instances == []


async def test_nothing_is_sent_for_an_empty_list(settings, fake_smtp):
    await EmailNotifier(replace(settings, smtp_host="x", alert_emails=("a@b.c",))).notify(SITE, [])
    assert fake_smtp.instances == []


async def test_smtp_failure_never_raises(settings, monkeypatch, caplog):
    def boom(*a, **k): raise OSError("connection refused")
    monkeypatch.setattr(smtplib, "SMTP", boom)
    await EmailNotifier(replace(settings, smtp_host="x", smtp_security="none", alert_emails=("a@b.c",))).notify(SITE, [broken(1)])
    assert "failed to send alert email" in caplog.text
