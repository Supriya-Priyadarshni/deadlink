from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.engine import make_url

from app.db import Base
from tests.conftest import TEST_DB_URL, alembic_config, ensure_database
import app.models  # noqa: F401


def migr_url():
    return str(make_url(TEST_DB_URL).set(database="deadlink_migrations_test").render_as_string(hide_password=False))


def test_upgrade_creates_the_schema_and_downgrade_removes_it(db_url):
    url = migr_url()
    ensure_database(url)
    cfg = alembic_config(url)
    command.downgrade(cfg, "base")
    command.upgrade(cfg, "head")
    engine = create_engine(url)
    try:
        insp = inspect(engine)
        assert {"sites", "links", "check_results"} <= set(insp.get_table_names())
        assert {c["name"] for c in insp.get_columns("sites")} == {"id", "url", "name", "check_interval_minutes", "is_active", "created_at"}
        assert {c["name"] for c in insp.get_columns("links")} == {"id", "site_id", "url", "source_page", "first_seen_at", "last_seen_at"}
        assert {c["name"] for c in insp.get_columns("check_results")} == {"id", "link_id", "checked_at", "status_code", "response_ms", "result", "error_detail"}
        assert any(u["column_names"] == ["site_id", "url"] for u in insp.get_unique_constraints("links"))          # unique (site_id, url)
        assert any(i["column_names"] == ["link_id", "checked_at"] for i in insp.get_indexes("check_results"))      # index (link_id, checked_at)
        fks = {(fk["constrained_columns"][0], fk["referred_table"], fk["options"].get("ondelete")) for t in ("links", "check_results") for fk in insp.get_foreign_keys(t)}
        assert fks == {("site_id", "sites", "CASCADE"), ("link_id", "links", "CASCADE")}
        with engine.connect() as c:                                                                                # CHECK constraint is enforced
            c.execute(text("INSERT INTO sites (url, name) VALUES ('https://x/', 'x')"))
            c.execute(text("INSERT INTO links (site_id, url) VALUES (1, 'https://x/')"))
            try:
                c.execute(text("INSERT INTO check_results (link_id, result) VALUES (1, 'weird')"))
                raised = False
            except Exception:
                raised = True
            c.rollback()
            assert raised
    finally:
        engine.dispose()
    command.downgrade(cfg, "base")
    engine = create_engine(url)
    try:
        assert not ({"sites", "links", "check_results"} & set(inspect(engine).get_table_names()))
    finally:
        engine.dispose()


def test_models_and_migration_agree(db_url):
    """No drift: autogenerate finds nothing to change between the ORM models and the migrated schema."""
    engine = create_engine(db_url)
    try:
        with engine.connect() as conn:
            diff = compare_metadata(MigrationContext.configure(conn, opts={"compare_type": True}), Base.metadata)
    finally:
        engine.dispose()
    assert diff == []
