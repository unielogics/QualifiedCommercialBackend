from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, field_validator


class BusinessEinRead(BaseModel):
    ein: str | None = None
    source: Literal["manual", "file"] | None = None
    source_label: str | None = None
    conflict: bool = False


class BusinessEinPatch(BaseModel):
    model_config = ConfigDict(extra="forbid")

    ein: str | None

    @field_validator("ein", mode="before")
    @classmethod
    def clean_ein(cls, value: object) -> str | None:
        from app.services.business_ein import normalize_ein

        return normalize_ein(value)
