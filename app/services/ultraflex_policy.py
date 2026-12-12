"""Versioned bank-screen settings kept in the existing settings store."""

from datetime import UTC, datetime
from typing import Literal

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.app_settings import AppSettings
from app.services.app_settings_lock import lock_app_settings
from app.services.ultraflex_bank_screen import BankScreenConfig

KEY = "ultraflex_bank_screen"


class Policy(BaseModel):
    model_config = ConfigDict(extra="forbid")
    version: int = Field(default=1, ge=1)
    bank: BankScreenConfig = Field(default_factory=BankScreenConfig)
    clear_miss_action: Literal["enhanced", "manual"] = "enhanced"


class PolicyWrite(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_version: int = Field(ge=1)
    bank: BankScreenConfig
    clear_miss_action: Literal["enhanced", "manual"] = "enhanced"


def _read(settings: AppSettings | None) -> Policy:
    stored = (settings.data or {}).get(KEY) if settings else None
    return Policy.model_validate(stored["policy"]) if stored else Policy()


async def read_policy(db: AsyncSession) -> Policy:
    return _read(await db.scalar(select(AppSettings).where(AppSettings.singleton.is_(True))))


async def publish_policy(db: AsyncSession, changes: PolicyWrite, actor_id) -> Policy:
    if changes.bank.required_periods != 3:
        raise HTTPException(422, "UltraFlex requires three complete statement periods.")
    await lock_app_settings(db)
    settings = await db.scalar(select(AppSettings).where(AppSettings.singleton.is_(True)))
    current = _read(settings)
    if current.version != changes.expected_version:
        raise HTTPException(409, "UltraFlex bank criteria changed. Reload to review the current version.")
    updated = Policy(
        version=current.version + 1, bank=changes.bank, clear_miss_action=changes.clear_miss_action
    )
    if settings is None:
        settings = AppSettings(singleton=True, data={})
        db.add(settings)
    settings.data = {
        **(settings.data or {}),
        KEY: {
            "policy": updated.model_dump(mode="json"),
            "published_at": datetime.now(UTC).isoformat(),
            "published_by": str(actor_id),
        },
    }
    await db.commit()
    return updated
