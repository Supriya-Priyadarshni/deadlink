# DeadLink: broken-link and uptime monitor

Register a website. DeadLink crawls its internal links, re-checks every one on a schedule, keeps the history, shows a dashboard, and emails you when something **newly** breaks.

![dashboard](docs/site.png)

One FastAPI service (API + web UI), one PostgreSQL database, an in-process scheduler. No Redis, no workers, no queue, no login.

## How it works

```mermaid
flowchart TD
    A[Add site] --> G{SSRF guard}
    G -- blocked --> X[400 rejected]
    G -- ok --> C[Crawl: fetch homepage, parse a href,<br/>normalize, same-domain only, depth/page limits]
    C --> L[(links<br/>unique site_id,url)]
    S[APScheduler<br/>per-site interval] --> K
    C --> K[Check every link<br/>async GET, per-host semaphore]
    K -- guard on every hop,<br/>connection pinned to checked IP --> W((the web))
    K --> R[(check_results<br/>index link_id,checked_at)]
    R --> T{ok to broken?}
    T -- yes --> M[Email digest via SMTP]
    R --> D[Dashboard + JSON API<br/>DISTINCT ON latest status, uptime]
```

1. **Add a site** (`POST /api/sites` or the form). The URL goes through the SSRF guard, then the site is stored and a crawl + first check start in the background.
2. **Crawl**: fetch the homepage with httpx, parse `<a href>` with BeautifulSoup, resolve relative links (honouring `<base>`), normalize (lowercase host, drop fragments and default ports, IDNA), keep **same-domain** links only (`www.` and bare domain count as the same site), breadth-first to a depth/page/link limit. Upsert into `links` (`ON CONFLICT (site_id, url) DO UPDATE last_seen_at`).
3. **SSRF guard** before every fetch (details below).
4. **Check**: async GET with timeouts behind a per-host semaphore, classify the answer, write a `check_results` row.
5. **Schedule**: APScheduler re-runs the check per site at its own interval, re-crawls daily, prunes old history daily.
6. **Alert**: when a link goes from working to not working, one email digest per site per run.
7. **Dashboard**: latest status per link (`DISTINCT ON`), broken list with "broken since", uptime over history.

## Data model

```
sites(id, url UNIQUE, name, check_interval_minutes, is_active, created_at)
links(id, site_id -> sites ON DELETE CASCADE, url, source_page, first_seen_at, last_seen_at,  UNIQUE(site_id, url))
check_results(id, link_id -> links ON DELETE CASCADE, checked_at, status_code, response_ms,
              result CHECK IN ('ok','broken','redirect','timeout','error'), error_detail,
              INDEX (link_id, checked_at))
```

Schema is managed by Alembic (`alembic/versions/0001_initial.py`). A test asserts the migration and the ORM models never drift apart.

### Latest status per link

```sql
SELECT DISTINCT ON (cr.link_id) cr.link_id, cr.checked_at, cr.status_code, cr.response_ms, cr.result, cr.error_detail
FROM check_results cr JOIN links l ON l.id = cr.link_id
WHERE l.site_id = :site_id
ORDER BY cr.link_id, cr.checked_at DESC, cr.id DESC;
```

The `(link_id, checked_at)` index serves the `ORDER BY`; `cr.id DESC` breaks timestamp ties deterministically. "Broken since" is the first check after the link's last good one, "uptime" is good checks over all checks in a window (`count(*) FILTER (WHERE result IN ('ok','redirect'))`). All in `app/queries.py`.

## The parts worth reading

### SSRF guard (`app/ssrf.py`, `app/safe_http.py`)

Anyone can register a URL, so every outbound request is treated as hostile input.

- Only `http`/`https`, a host, no credentials in the URL.
- The host is **resolved** and **every** returned address must be globally routable (`ipaddress.is_global`, plus explicit multicast/loopback/link-local/reserved checks). That covers `localhost`, `10.x`, `172.16/12`, `192.168.x`, `169.254.169.254` (cloud metadata), CGNAT `100.64/10`, IPv6 `::1`, `fe80::`, `fc00::/7`, IPv4-mapped (`::ffff:127.0.0.1`), NAT64 and 6to4 forms.
- Because the **resolved address** is checked, not the text, obfuscated forms (`http://2130706433/`, `http://0x7f000001/`, `http://127.1/`) are caught too. Tested against the real system resolver.
- **Re-checked on every redirect hop.** Redirects are followed manually (`follow_redirects=False`), so a public page that redirects to `http://169.254.169.254/` is refused before any request to it is made.
- **DNS-rebinding defence**: the connection is pinned to the validated IP (the URL host becomes the IP; the `Host` header and the TLS SNI/verification name stay the real host). There is no second DNS lookup an attacker could change between check and connect.
- Environment proxies are ignored (they would bypass the pin) and keep-alive is off (a pinned connection must not be reused across host names).
- `ALLOW_PRIVATE_HOSTS=true` disables the guard. It exists only for local development and tests; the app never sets it.

### Async concurrency and politeness (`app/limits.py`, `app/checker.py`)

`HostLimiter` is two layers of `asyncio.Semaphore`: per host (default 5) and global (default 20). A flooded host queues behind its own limit and cannot starve other hosts (tested: a slow host's queue does not delay a fast one). Timeouts are layered: per-phase httpx timeouts plus a wall-clock cap for the whole URL including redirects, so a server that drips bytes cannot hold a slot forever.

### Classification

| Final answer | `result` | `status_code` |
|---|---|---|
| 2xx, no redirect | `ok` | the status |
| redirect chain ending in 2xx | `redirect` | the first redirect code (detail: `301 -> final url (n redirects)`) |
| 4xx / 5xx (also after redirects) | `broken` | the final status |
| no response in time | `timeout` | null |
| DNS failure, refused, TLS error, redirect loop, blocked target | `error` | null |

Timeouts, network errors and 5xx are retried once (configurable) before being recorded, so a one-second blip does not page you.

### Alerting (`app/alerts.py`)

An alert fires on a **working -> not working** transition (`ok`/`redirect` -> `broken`/`timeout`/`error`), computed against each link's previous latest result. One email digest per site per run, truncated at 50 links. Decisions, on purpose:

- A link that was already broken is **not** re-alerted.
- The **first check run of a new site never emails**: registering a site with 20 existing dead links should not send a flood. They are on the dashboard.
- A link discovered later that is already broken *does* alert.
- An SMTP failure is logged and never fails the check run (results are saved before notifying).
- Subjects are stripped of newlines, HTML parts are escaped, recipients come from config only.

### Scheduler (`app/scheduler.py`)

`AsyncIOScheduler`, in-process, memory job store. The **database is the source of truth**: on startup jobs are rebuilt from the `sites` table, and API changes (add / pause / interval change / delete) re-sync the affected site. `max_instances=1` and `coalesce=True` stop a slow check overlapping itself or piling up after downtime. A never-checked or overdue site runs shortly after start; otherwise the next run is `last check + interval`. Run **one** process (the Docker entrypoint uses `--workers 1`); several workers would each run every job.

## Run it

### Docker (app + Postgres + a mail catcher)

```bash
cp .env.example .env          # optional
docker compose up --build
# app:        http://localhost:8000      API docs: http://localhost:8000/docs
# alert mail: http://localhost:8025      (Mailpit; set ALERT_EMAILS first)
```

### Locally

```bash
python -m venv .venv && source .venv/bin/activate        # Windows: .venv\Scripts\activate
pip install -r requirements-dev.txt
docker compose up -d db                                  # or any PostgreSQL 14+
export DATABASE_URL=postgresql+psycopg://deadlink:deadlink@localhost:5432/deadlink
alembic upgrade head
uvicorn app.main:create_app --factory --reload
```

### Try it on a site that has broken links

```bash
python scripts/demo_site.py &                            # serves http://127.0.0.1:9001/ with 404s, a 500, a slow page, a redirect
ALLOW_PRIVATE_HOSTS=true MIN_INTERVAL_MINUTES=1 uvicorn app.main:create_app --factory
curl -X POST localhost:8000/api/sites -H 'content-type: application/json' \
     -d '{"url":"http://127.0.0.1:9001/","name":"Demo","check_interval_minutes":1}'
curl -X POST 'http://127.0.0.1:9001/__control?break=/pricing&status=500'     # break a healthy page; wait one interval
```

`ALLOW_PRIVATE_HOSTS=true` is needed only because the demo site is on loopback, which the guard blocks by default.

## API

| | |
|---|---|
| `POST /api/sites` | `{url, name?, check_interval_minutes?}` -> 201; 400 blocked/invalid, 409 duplicate or limit |
| `GET /api/sites`, `GET /api/sites/{id}` | list; detail with link counts and 30-day uptime |
| `PATCH /api/sites/{id}` | `{name?, check_interval_minutes?, is_active?}` |
| `DELETE /api/sites/{id}` | removes the site, its links and history |
| `POST /api/sites/{id}/check`, `/crawl` | run now (202) |
| `GET /api/sites/{id}/links?status=&limit=&offset=` | latest status per link; `status`: ok, redirect, broken, timeout, error, bad, unchecked |
| `GET /api/sites/{id}/broken` | failing links with `broken_since` |
| `GET /api/sites/{id}/uptime?days=30` | uptime %, average response, per-day series |
| `GET /api/links/{id}/history` | the last N checks of one link |
| `GET /healthz` | liveness + DB check |

The dashboard (`/`, `/sites/{id}`, `/links/{id}`) is server-rendered Jinja with no JavaScript, light/dark aware.

## Configuration

All environment variables, defaults in `.env.example`: `DATABASE_URL`, `BASE_URL`, `ALERT_EMAILS`, `SMTP_*`, `CRAWL_MAX_DEPTH/PAGES`, `MAX_LINKS_PER_SITE`, `REQUEST_TIMEOUT_SECONDS`, `TOTAL_TIMEOUT_SECONDS`, `MAX_REDIRECTS`, `PER_HOST_CONCURRENCY`, `GLOBAL_CONCURRENCY`, `CHECK_RETRIES`, `RECRAWL_HOURS`, `MIN_INTERVAL_MINUTES`, `MAX_SITES`, `RETENTION_DAYS`, `ALLOW_PRIVATE_HOSTS`.

## Tests (242)

```bash
docker compose up -d db
python -m pytest
```

They run against real PostgreSQL (`TEST_DATABASE_URL`, default `deadlink_test` on localhost; created automatically) because `DISTINCT ON`, `FILTER` and `ON CONFLICT` are Postgres features, and the schema under test is the real Alembic migration. The web is faked with `httpx.MockTransport`; DNS with a fake resolver.

| File | Covers |
|---|---|
| `test_ssrf.py` | every private/reserved range, IPv6 and mapped forms, obfuscated IPs through the real resolver, mixed DNS answers |
| `test_safe_http.py` | IP pinning + Host/SNI, DNS-rebinding, per-hop re-check, redirect to metadata/loopback/ftp, loops, body cap, wall-clock timeout |
| `test_crawler.py` | normalization, same-domain rules, depth/page/link budgets, cycles, redirects to `www`, non-HTML, host-name validation |
| `test_checker.py` | each classification, retries, per-host and global concurrency limits, no head-of-line blocking |
| `test_queries.py` | latest-per-link, ties, broken-since streaks, uptime windows, filters, upsert idempotence, cascade, pruning |
| `test_alerts.py` | transition matrix, first-run rule, message building, header injection, HTML escaping, SMTP paths and failure |
| `test_monitor.py` | crawl -> check -> history -> alert end to end, no repeat alerts, recovery, overlapping runs |
| `test_scheduler.py` | job set follows the DB, intervals, next-run times, pause/delete, housekeeping |
| `test_api.py` | endpoints, validation, SSRF rejections, dashboard pages, forms |
| `test_migrations.py` | upgrade/downgrade, constraints and index, no model/migration drift |

## Security notes

- **There is no login.** Run it on a private network or behind your reverse proxy's auth. The SSRF guard, `MAX_SITES` and `MIN_INTERVAL_MINUTES` limit what an anonymous user can make it do, but they are not authentication.
- Never enable `ALLOW_PRIVATE_HOSTS` on a reachable server.
- DeadLink does not read `robots.txt`; politeness is the per-host concurrency cap. Only register sites you are allowed to monitor.
- SMTP credentials come from the environment only.

## Limits and next steps

- It checks what the server returns. JavaScript-rendered links are not discovered; external links are not monitored (by design: same-domain only).
- Single process (the scheduler is in-process). To scale out, move scheduling to a leader/lock or a queue.
- No recovery emails, no per-site recipients, no authentication. All are small additions on top of the existing transition logic.
- `latest status` is computed with `DISTINCT ON` over the history; for very large histories keep a `last_result` column on `links` or a materialized view.

## Windows quick start (PowerShell)

Install Python 3.12, Git and start Docker Desktop (Linux container mode). Open
PowerShell in the extracted repository root (the folder containing `Dockerfile`).

```powershell
Copy-Item .env.example .env
docker compose up --build -d
docker compose ps
Invoke-RestMethod http://localhost:8000/healthz
Start-Process http://localhost:8000
```

To run all tests against the local PostgreSQL container:

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements-dev.txt
$env:REQUIRE_POSTGRES = "1"
.\.venv\Scripts\python.exe -m pytest -q -rs
Remove-Item Env:REQUIRE_POSTGRES
```

Test a website you own or have permission to monitor using the dashboard;
verify that links appear with status and history. The API docs are at
http://localhost:8000/docs; Mailpit is at http://localhost:8025.
To stop the services without deleting the database: `docker compose down`.

The GitHub Actions workflow runs the full test suite with PostgreSQL 16 on
Linux. Compose binds all development ports to loopback by default, and the
entrypoint script is kept in LF format even on Windows. Public hosting is
**not** enabled by this setup; use authenticated access, HTTPS, a restricted
network, production credentials, a managed/backed-up database and one
scheduler worker before exposing the service beyond your machine.
