import argparse
import os
import sys
from dataclasses import replace
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import OperationalError

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.config import Settings  # noqa: E402
from app.db import make_session_factory  # noqa: E402

TEST_DB_URL = os.environ.get("TEST_DATABASE_URL", "postgresql+psycopg://deadlink:deadlink@localhost:5432/deadlink_test")


def alembic_config(url: str) -> Config:
    cfg = Config(str(ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(ROOT / "alembic"))
    cfg.cmd_opts = argparse.Namespace(x=[f"url={url}"])
    return cfg


def ensure_database(url: str) -> None:
    u = make_url(url)
    admin = create_engine(u.set(database="postgres"), isolation_level="AUTOCOMMIT")
    try:
        with admin.connect() as c:
            if not c.execute(text("SELECT 1 FROM pg_database WHERE datname = :n"), {"n": u.database}).scalar():
                c.execute(text(f'CREATE DATABASE "{u.database}"'))
    except OperationalError as e:
        if os.environ.get("REQUIRE_POSTGRES") == "1":
            pytest.fail(f"Required PostgreSQL database is not reachable: {e}")
        pytest.skip(f"PostgreSQL not reachable ({e.__class__.__name__}). Start one (docker compose up -d db) "
                    f"or set TEST_DATABASE_URL.", allow_module_level=True)
    finally:
        admin.dispose()


@pytest.fixture(scope="session")
def db_url():
    ensure_database(TEST_DB_URL)
    cfg = alembic_config(TEST_DB_URL)
    command.downgrade(cfg, "base")
    command.upgrade(cfg, "head")          # the schema under test is the real migration
    return TEST_DB_URL


@pytest.fixture()
def settings(db_url) -> Settings:
    return Settings(database_url=db_url, scheduler_enabled=False, check_retries=0, retry_backoff_seconds=0.0,
                    request_timeout_seconds=2.0, total_timeout_seconds=5.0, per_host_concurrency=5, global_concurrency=20)


@pytest.fixture()
def sf(db_url):
    engine = create_engine(db_url, pool_pre_ping=True)
    with engine.begin() as c:
        c.execute(text("TRUNCATE sites, links, check_results RESTART IDENTITY CASCADE"))
    yield make_session_factory(engine)
    engine.dispose()


@pytest.fixture()
def session(sf):
    with sf() as s:
        yield s


@pytest.fixture()
def fast(settings):
    """Settings without DB: for pure HTTP tests."""
    return replace(settings, request_timeout_seconds=1.0, total_timeout_seconds=3.0)
