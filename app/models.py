"""The three tables. Constraints and the (link_id, checked_at) index mirror the Alembic migration."""
from __future__ import annotations

from datetime import datetime

from sqlalchemy import (BigInteger, Boolean, CheckConstraint, DateTime, ForeignKey, Index, Integer, String,
                        Text, UniqueConstraint, func)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from .db import Base

RESULTS = ("ok", "broken", "redirect", "timeout", "error")
GOOD = ("ok", "redirect")              # the link works
BAD = ("broken", "timeout", "error")   # the link does not


class Site(Base):
    __tablename__ = "sites"

    id: Mapped[int] = mapped_column(primary_key=True)
    url: Mapped[str] = mapped_column(String(2048), unique=True)
    name: Mapped[str] = mapped_column(String(200))
    check_interval_minutes: Mapped[int] = mapped_column(Integer, default=60, server_default="60")
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, server_default="true")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())

    links: Mapped[list["Link"]] = relationship(back_populates="site", cascade="all, delete-orphan", passive_deletes=True)


class Link(Base):
    __tablename__ = "links"
    __table_args__ = (UniqueConstraint("site_id", "url", name="uq_links_site_url"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    site_id: Mapped[int] = mapped_column(ForeignKey("sites.id", ondelete="CASCADE"), index=True)
    url: Mapped[str] = mapped_column(String(2048))
    source_page: Mapped[str | None] = mapped_column(String(2048))
    first_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    last_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())

    site: Mapped[Site] = relationship(back_populates="links")
    results: Mapped[list["CheckResult"]] = relationship(back_populates="link", cascade="all, delete-orphan", passive_deletes=True)


class CheckResult(Base):
    __tablename__ = "check_results"
    __table_args__ = (
        Index("ix_check_results_link_checked", "link_id", "checked_at"),
        CheckConstraint("result IN ('ok','broken','redirect','timeout','error')", name="ck_check_results_result"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    link_id: Mapped[int] = mapped_column(ForeignKey("links.id", ondelete="CASCADE"))
    checked_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    status_code: Mapped[int | None] = mapped_column(Integer)
    response_ms: Mapped[int | None] = mapped_column(Integer)
    result: Mapped[str] = mapped_column(String(16))
    error_detail: Mapped[str | None] = mapped_column(Text)

    link: Mapped[Link] = relationship(back_populates="results")
