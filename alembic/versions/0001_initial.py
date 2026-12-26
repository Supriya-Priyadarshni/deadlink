"""sites, links, check_results

Revision ID: 0001
Revises:
Create Date: 2026-12-14
"""
import sqlalchemy as sa
from alembic import op

revision = "0001"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "sites",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("url", sa.String(2048), nullable=False),
        sa.Column("name", sa.String(200), nullable=False),
        sa.Column("check_interval_minutes", sa.Integer(), nullable=False, server_default="60"),
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.UniqueConstraint("url", name="uq_sites_url"),
    )
    op.create_table(
        "links",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("site_id", sa.Integer(), sa.ForeignKey("sites.id", ondelete="CASCADE"), nullable=False),
        sa.Column("url", sa.String(2048), nullable=False),
        sa.Column("source_page", sa.String(2048)),
        sa.Column("first_seen_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("last_seen_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.UniqueConstraint("site_id", "url", name="uq_links_site_url"),
    )
    op.create_index("ix_links_site_id", "links", ["site_id"])
    op.create_table(
        "check_results",
        sa.Column("id", sa.BigInteger(), primary_key=True),
        sa.Column("link_id", sa.Integer(), sa.ForeignKey("links.id", ondelete="CASCADE"), nullable=False),
        sa.Column("checked_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("status_code", sa.Integer()),
        sa.Column("response_ms", sa.Integer()),
        sa.Column("result", sa.String(16), nullable=False),
        sa.Column("error_detail", sa.Text()),
        sa.CheckConstraint("result IN ('ok','broken','redirect','timeout','error')", name="ck_check_results_result"),
    )
    op.create_index("ix_check_results_link_checked", "check_results", ["link_id", "checked_at"])


def downgrade() -> None:
    op.drop_index("ix_check_results_link_checked", table_name="check_results")
    op.drop_table("check_results")
    op.drop_index("ix_links_site_id", table_name="links")
    op.drop_table("links")
    op.drop_table("sites")
