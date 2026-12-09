"""Pre-PIN room context carries language/mode without financial state or credentials."""
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from app.routers import buckets
from app.schemas.bucket import BucketRequestInfoRead


def link():
    return SimpleNamespace(id=uuid4(), bucket_id=uuid4(),
        bucket=SimpleNamespace(name="Example room", client_name="Example", purpose="Saved blueprint"),
        recipient_name="Example Owner", recipient_email="owner@example.com", passcode_hash="private-hash", status="active")


@pytest.mark.parametrize(("context", "expected_locale", "expected_mode"), [
    (("es", "en", "blueprint"), "es", "blueprint"),
    ((None, "es", "blueprint"), "es", "blueprint"),
    (("en", "es", "application"), "en", "application"),
    (("fr", "de", "unrecognized"), "en", "application"),
])
async def test_canonical_room_exposes_only_safe_localized_display_context(monkeypatch, context, expected_locale, expected_mode):
    room = link()
    monkeypatch.setattr(buckets, "_load_upload_link_or_404", AsyncMock(return_value=room))
    db = SimpleNamespace(execute=AsyncMock(return_value=SimpleNamespace(first=lambda: context)))
    data = await buckets.request_link_info("existing-room", db)
    assert data.locale == expected_locale and data.experience_mode == expected_mode
    public = data.model_dump()
    assert set(public) == {"bucket", "recipient_name", "recipient_email", "requires_passcode", "status", "locale", "experience_mode"}
    assert "private-hash" not in str(public) and "intake_state" not in str(public)
    query = db.execute.await_args.args[0]
    params = query.compile().params
    assert params["bucket_id_1"] == room.bucket_id
    assert params["bucket_upload_link_id_1"] == room.id


async def test_basic_room_keeps_application_mode_and_profile_language(monkeypatch):
    room = link()
    monkeypatch.setattr(buckets, "_load_upload_link_or_404", AsyncMock(return_value=room))
    db = SimpleNamespace(execute=AsyncMock(side_effect=[SimpleNamespace(first=lambda: None),
        SimpleNamespace(scalar_one_or_none=lambda: "es")]))
    data = await buckets.request_link_info("basic-room", db)
    assert data.locale == "es" and data.experience_mode == "application"


def test_legacy_info_payload_defaults_are_compatible():
    data = BucketRequestInfoRead(bucket={"name": "Room"}, recipient_name="Owner", recipient_email=None,
        requires_passcode=True, status="active")
    assert data.locale == "en" and data.experience_mode == "application"
