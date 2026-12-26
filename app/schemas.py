from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

StatusFilter = Literal["ok", "redirect", "broken", "timeout", "error", "bad", "unchecked"]


class SiteCreate(BaseModel):
    url: str = Field(min_length=3, max_length=2000)
    name: str | None = Field(None, max_length=200)
    check_interval_minutes: int = Field(60, ge=1, le=10080)


class SiteUpdate(BaseModel):
    name: str | None = Field(None, min_length=1, max_length=200)
    check_interval_minutes: int | None = Field(None, ge=1, le=10080)
    is_active: bool | None = None


class SiteOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: int
    url: str
    name: str
    check_interval_minutes: int
    is_active: bool
    created_at: datetime


class SiteDetail(SiteOut):
    summary: dict
    uptime: dict
