"""FastAPI app: JSON API + a small server-rendered dashboard (no login, no JS required)."""
from __future__ import annotations

import asyncio
import logging
import os
import socket
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Annotated

from fastapi import BackgroundTasks, Depends, FastAPI, Form, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from sqlalchemy import text
from sqlalchemy.orm import Session

from . import __version__, queries, repo
from .alerts import EmailNotifier
from .config import Settings, get_settings
from .crawler import normalize_url
from .db import make_engine, make_session_factory
from .models import Link, Site
from .monitor import Monitor
from .scheduler import SchedulerService
from .schemas import SiteCreate, SiteDetail, SiteOut, SiteUpdate, StatusFilter
from .ssrf import BlockedURLError

BASE = Path(__file__).parent
PAGE_SIZE = 50
log = logging.getLogger("deadlink")


class RegistrationError(Exception):
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.message, self.status = message, status


# ---- template helpers ---------------------------------------------------------------------------

def _ago(dt: datetime | None) -> str:
    if dt is None:
        return "never"
    secs = int((datetime.now(timezone.utc) - dt).total_seconds())
    if secs < 60:
        return "just now"
    for unit, size in (("d", 86400), ("h", 3600), ("m", 60)):
        if secs >= size:
            return f"{secs // size}{unit} ago"
    return "just now"


def _fmt(dt: datetime | None) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M UTC") if dt else "-"


def _day_bars(days: list[dict], width: int = 560, height: int = 60) -> list[dict]:
    if not days:
        return []
    w = max(4, min(24, width // max(len(days), 1) - 2))
    out = []
    for i, d in enumerate(days):
        pct = d["uptime_pct"]
        h = max(2, round(height * pct / 100))
        out.append({"x": i * (w + 2), "y": height - h, "w": w, "h": h, "pct": pct, "day": d["day"], "checks": d["checks"],
                    "cls": "good" if pct >= 99 else "warn" if pct >= 90 else "bad"})
    return out


def _spark(history: list[dict], width: int = 300, height: int = 40) -> str:
    pts = [h["response_ms"] for h in reversed(history) if h["response_ms"] is not None]
    if len(pts) < 2:
        return ""
    hi = max(pts) or 1
    step = width / (len(pts) - 1)
    return " ".join(f"{i * step:.1f},{height - (v / hi) * (height - 4) - 2:.1f}" for i, v in enumerate(pts))


def get_session(request: Request):
    with request.app.state.sf() as session:
        yield session


Db = Annotated[Session, Depends(get_session)]


# ---- app factory --------------------------------------------------------------------------------

def create_app(settings: Settings | None = None, *, monitor: Monitor | None = None) -> FastAPI:
    settings = settings or get_settings()
    if not logging.getLogger().handlers:      # uvicorn only configures its own loggers
        logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO").upper(), format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    engine = make_engine(settings.database_url)
    sf = make_session_factory(engine)
    monitor = monitor or Monitor(settings, sf, notifier=EmailNotifier(settings))
    scheduler = SchedulerService(settings, sf, monitor)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        if settings.scheduler_enabled:
            scheduler.start()
        yield
        scheduler.shutdown()
        await monitor.aclose()
        engine.dispose()

    app = FastAPI(title="DeadLink", version=__version__, lifespan=lifespan,
                  description="Broken-link and uptime monitor. No login: run it behind your own network controls.")
    app.state.settings, app.state.sf, app.state.monitor, app.state.scheduler = settings, sf, monitor, scheduler
    app.mount("/static", StaticFiles(directory=BASE / "static"), name="static")
    templates = Jinja2Templates(directory=BASE / "templates")
    templates.env.filters.update(ago=_ago, fmt=_fmt)

    def sched_sync(site_id: int) -> None:
        if settings.scheduler_enabled:
            scheduler.sync_site(site_id)

    def require_site(session: Session, site_id: int) -> Site:
        site = repo.get_site(session, site_id)
        if site is None:
            raise HTTPException(404, "site not found")
        return site

    async def register(session: Session, url: str, name: str | None, interval: int) -> Site:
        raw = url.strip()
        if "://" not in raw:
            raw = "https://" + raw
        norm = normalize_url(raw)
        if norm is None:
            raise RegistrationError("Enter a valid http(s) URL.")
        if interval < settings.min_interval_minutes:
            raise RegistrationError(f"Check interval must be at least {settings.min_interval_minutes} minutes.")
        try:
            await monitor.fetcher.guard.resolve(norm)       # SSRF guard before we ever store or fetch the URL
        except BlockedURLError as e:
            raise RegistrationError(f"That URL is not allowed: {e}") from e
        except socket.gaierror:
            raise RegistrationError("Could not resolve that host name.") from None
        if repo.count_sites(session) >= settings.max_sites:
            raise RegistrationError(f"Site limit reached ({settings.max_sites}).", 409)
        host = norm.split("//", 1)[1].split("/", 1)[0]
        try:
            site = repo.create_site(session, norm, (name or "").strip() or host, interval)
        except repo.DuplicateSite:
            raise RegistrationError("That site is already registered.", 409) from None
        sched_sync(site.id)
        return site

    # ---- JSON API -------------------------------------------------------------------------------

    @app.get("/healthz", tags=["meta"])
    def healthz(session: Db):
        session.execute(text("SELECT 1"))
        return {"status": "ok", "version": __version__}

    @app.post("/api/sites", response_model=SiteOut, status_code=201, tags=["sites"])
    async def api_create_site(body: SiteCreate, bg: BackgroundTasks, session: Db):
        try:
            site = await register(session, body.url, body.name, body.check_interval_minutes)
        except RegistrationError as e:
            raise HTTPException(e.status, e.message) from None
        bg.add_task(monitor.initial_run, site.id)
        return site

    @app.get("/api/sites", response_model=list[SiteOut], tags=["sites"])
    def api_list_sites(session: Db):
        return repo.list_sites(session)

    @app.get("/api/sites/{site_id}", response_model=SiteDetail, tags=["sites"])
    def api_get_site(site_id: int, session: Db):
        site = require_site(session, site_id)
        return {**SiteOut.model_validate(site).model_dump(), "summary": queries.site_summary(session, site_id),
                "uptime": queries.uptime(session, site_id)}

    @app.patch("/api/sites/{site_id}", response_model=SiteOut, tags=["sites"])
    def api_update_site(site_id: int, body: SiteUpdate, session: Db):
        site = require_site(session, site_id)
        if body.check_interval_minutes is not None:
            if body.check_interval_minutes < settings.min_interval_minutes:
                raise HTTPException(422, f"check_interval_minutes must be at least {settings.min_interval_minutes}")
            site.check_interval_minutes = body.check_interval_minutes
        if body.name is not None:
            site.name = body.name
        if body.is_active is not None:
            site.is_active = body.is_active
        session.commit()
        sched_sync(site_id)
        return site

    @app.delete("/api/sites/{site_id}", status_code=204, tags=["sites"])
    def api_delete_site(site_id: int, session: Db):
        if not repo.delete_site(session, site_id):
            raise HTTPException(404, "site not found")
        if settings.scheduler_enabled:
            scheduler.remove_site(site_id)

    @app.post("/api/sites/{site_id}/crawl", status_code=202, tags=["actions"])
    def api_crawl(site_id: int, bg: BackgroundTasks, session: Db):
        require_site(session, site_id)
        bg.add_task(monitor.recrawl_and_check, site_id)
        return {"status": "accepted"}

    @app.post("/api/sites/{site_id}/check", status_code=202, tags=["actions"])
    def api_check(site_id: int, bg: BackgroundTasks, session: Db):
        require_site(session, site_id)
        bg.add_task(monitor.safe_check, site_id)
        return {"status": "accepted"}

    @app.get("/api/sites/{site_id}/links", tags=["links"])
    def api_links(site_id: int, session: Db, status: StatusFilter | None = None,
                  limit: int = Query(100, ge=1, le=500), offset: int = Query(0, ge=0)):
        require_site(session, site_id)
        return {"total": queries.count_links(session, site_id, status),
                "items": queries.links_with_status(session, site_id, status, limit, offset)}

    @app.get("/api/sites/{site_id}/broken", tags=["links"])
    def api_broken(site_id: int, session: Db):
        require_site(session, site_id)
        return queries.broken_links(session, site_id)

    @app.get("/api/sites/{site_id}/uptime", tags=["links"])
    def api_uptime(site_id: int, session: Db, days: int = Query(30, ge=1, le=365)):
        require_site(session, site_id)
        return {**queries.uptime(session, site_id, days), "by_day": queries.uptime_by_day(session, site_id, days)}

    @app.get("/api/links/{link_id}/history", tags=["links"])
    def api_link_history(link_id: int, session: Db, limit: int = Query(50, ge=1, le=500)):
        if session.get(Link, link_id) is None:
            raise HTTPException(404, "link not found")
        return queries.link_history(session, link_id, limit)

    # ---- dashboard ------------------------------------------------------------------------------

    def render(request: Request, name: str, http_status: int = 200, **ctx):
        return templates.TemplateResponse(request, name, ctx, status_code=http_status)

    def index_context(session: Session, error: str | None = None, form: dict | None = None) -> dict:
        rows = []
        for site in repo.list_sites(session):
            rows.append({"site": site, "summary": queries.site_summary(session, site.id), "uptime": queries.uptime(session, site.id)})
        return {"rows": rows, "error": error, "form": form or {}, "min_interval": settings.min_interval_minutes}

    @app.get("/", response_class=HTMLResponse, include_in_schema=False)
    def index(request: Request, session: Db):
        return render(request, "index.html", **index_context(session))

    @app.post("/sites", include_in_schema=False)
    async def form_create_site(request: Request, bg: BackgroundTasks, session: Db, url: str = Form(...),
                               name: str = Form(""), check_interval_minutes: int = Form(60)):
        try:
            site = await register(session, url, name, check_interval_minutes)
        except RegistrationError as e:
            return render(request, "index.html", http_status=e.status,
                          **index_context(session, e.message, {"url": url, "name": name, "interval": check_interval_minutes}))
        bg.add_task(monitor.initial_run, site.id)
        return RedirectResponse(f"/sites/{site.id}", status_code=303)

    @app.get("/sites/{site_id}", response_class=HTMLResponse, include_in_schema=False)
    def site_page(request: Request, site_id: int, session: Db, status: StatusFilter | None = None, page: int = Query(1, ge=1)):
        site = require_site(session, site_id)
        total = queries.count_links(session, site_id, status)
        job = scheduler.scheduler.get_job(scheduler.check_job_id(site_id)) if settings.scheduler_enabled else None
        return render(request, "site.html", site=site, summary=queries.site_summary(session, site_id),
                      uptime=queries.uptime(session, site_id), bars=_day_bars(queries.uptime_by_day(session, site_id)),
                      broken=queries.broken_links(session, site_id), status=status, page=page,
                      pages=max(1, -(-total // PAGE_SIZE)), total=total,
                      links=queries.links_with_status(session, site_id, status, PAGE_SIZE, (page - 1) * PAGE_SIZE),
                      next_check=job.next_run_time if job else None)

    @app.get("/links/{link_id}", response_class=HTMLResponse, include_in_schema=False)
    def link_page(request: Request, link_id: int, session: Db):
        link = session.get(Link, link_id)
        if link is None:
            raise HTTPException(404, "link not found")
        history = queries.link_history(session, link_id, 100)
        return render(request, "link.html", link=link, history=history, spark=_spark(history))

    @app.post("/sites/{site_id}/check", include_in_schema=False)
    def form_check(site_id: int, bg: BackgroundTasks, session: Db):
        require_site(session, site_id)
        bg.add_task(monitor.safe_check, site_id)
        return RedirectResponse(f"/sites/{site_id}", status_code=303)

    @app.post("/sites/{site_id}/crawl", include_in_schema=False)
    def form_crawl(site_id: int, bg: BackgroundTasks, session: Db):
        require_site(session, site_id)
        bg.add_task(monitor.recrawl_and_check, site_id)
        return RedirectResponse(f"/sites/{site_id}", status_code=303)

    @app.post("/sites/{site_id}/toggle", include_in_schema=False)
    def form_toggle(site_id: int, session: Db):
        site = require_site(session, site_id)
        site.is_active = not site.is_active
        session.commit()
        sched_sync(site_id)
        return RedirectResponse(f"/sites/{site_id}", status_code=303)

    @app.post("/sites/{site_id}/delete", include_in_schema=False)
    def form_delete(site_id: int, session: Db):
        repo.delete_site(session, site_id)
        if settings.scheduler_enabled:
            scheduler.remove_site(site_id)
        return RedirectResponse("/", status_code=303)

    return app
