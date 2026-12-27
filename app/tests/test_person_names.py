"""Use the real staged intake and profile resolution path, without real borrowers or providers."""

from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from fastapi import HTTPException
from pydantic import ValidationError
from sqlalchemy import func, select

from app.enums import Role
from app.models.application_profile import ApplicationOwner
from app.models.public_underwriting_intake import PublicUnderwritingIntake
from app.models.ultraflex_draft import UltraFlexDraft
from app.routers import application_profiles as routes
from app.schemas.application_profile import FileOwnerCreate, FileOwnerPatch, FileOwnerReview
from app.services import application_profiles as profiles
from app.services import (
    credit_links,
    credit_requirement_sync,
    owner_credit_review,
    owner_statements,
)
from app.services.person_names import is_person_name, is_person_name_pair
from app.tests.test_owner_credit_collection_sync import (
    db_with_reports,
    person,
    stub_verification_dependencies,
)
from app.tests.test_ultraflex_sessions import (
    URL,
    browser,
    database,  # noqa: F401
    staged_app,  # noqa: F401
)


@pytest.mark.parametrize("name", [
    None, "", " ", "ULTRAFLEX applicant", "Ultra Flex", "solicitante", "Loan applicant",
    "N/A", "unknown", "First Name", "Last Name", "Test User", "Your Name",
    "Usuario@domain.invalid", "https://example.test", "2125550100", "Bluebird LLC",
    "qwerty", "xxxxx", "123", "---", "Business owner", "ＵｌｔｒａＦｌｅｘ", "Ultra\u200bFlex",
])
def test_clear_non_names_are_not_people(name):
    assert not is_person_name(name)
    with pytest.raises(ValidationError):
        FileOwnerCreate(first_name=name, last_name="Chen")
    with pytest.raises(ValidationError):
        FileOwnerPatch(last_name=name)


@pytest.mark.parametrize(("first", "last"), [
    ("A", "Ng"), ("María José", "del Río"), ("Jean-Luc", "O’Neill"), ("李", "雷"),
    ("فاطمة", "الزهراء"), ("आशीष", "कुमार"), ("Hannah", "Buff"), ("Jane", "Doe"),
    ("Will", "Love"), ("Ana", "Testa"), ("J.", "Díaz-Soto"), ("Jordan", "Sample"),
])
def test_diverse_names_survive_unchanged(first, last):
    assert is_person_name_pair(first, last)
    created = FileOwnerCreate(first_name=first, last_name=last)
    assert (created.first_name, created.last_name) == (first, last)


@pytest.mark.asyncio
async def test_staff_opening_an_incomplete_file_never_creates_a_sole_owner(staged_app):  # noqa: F811
    app, db, _, deliveries = staged_app
    contact = {"email": "example@example.com", "phone": "2025550142"}
    async with browser(app) as client:
        response = await client.post(f"{URL}/start", json={
            "contact": contact, "privacy_acknowledged": True,
            "application_flow": "banking_first", "verification_flow": "sms_first",
        })
        assert response.status_code == 200
        assert response.json()["contact"]["full_name"] is None
        draft = await db.scalar(select(UltraFlexDraft))
        intake = await db.get(PublicUnderwritingIntake, draft.intake_id)
        staff = SimpleNamespace(id=uuid4(), role=Role.SUPER_ADMIN)
        for role, name in [(None, "UltraFlex applicant"), ("representative", "Jordan Carter"), ("owner", "Diana Pérez")]:
            draft.applicant_role = role
            intake.full_name = name
            await db.flush()
            profile = await profiles.resolve_profile(db, "intake", intake.id, staff)
            assert profile.id == draft.profile_id
            assert await profiles.owner_rows(db, profile) == []
            assert intake.email == contact["email"] and intake.phone.endswith(contact["phone"])
            assert not (await profiles.verification_state(db, profile)).ready_for_step_2
        assert await db.scalar(select(func.count()).select_from(PublicUnderwritingIntake)) == 1
        deliveries.assert_not_awaited()


@pytest.mark.asyncio
async def test_existing_placeholder_needs_correction_then_explicit_review(monkeypatch):
    owner = person(first_name="UltraFlex", last_name="applicant", credit_pull_id=None, credit_pulled_at=None)
    profile = SimpleNamespace(id=owner.profile_id, dealer_id=None, bank_verification_override_at=None)
    db = db_with_reports([])
    stub_verification_dependencies(monkeypatch, [owner])
    read = (await profiles.owner_reads_current(db, profile))[0]
    assert read.first_name == read.last_name == read.full_name == ""
    assert read.id == owner.id and read.email == owner.email and read.phone == owner.phone
    assert owner.first_name == "UltraFlex" and owner.last_name == "applicant"
    assert read.ownership_pct == 100 and read.backfill_needs_review
    state = await profiles.verification_state(db, profile)
    assert state.ownership_total == 100 and not state.ownership_complete
    assert not state.ready_for_step_2 and not state.unlocked and state.ownership_blockers
    assert await credit_links.candidate_pulls(db, profile, owner) == []
    assert not credit_links.match_evidence(owner, SimpleNamespace(
        legal_first_name="UltraFlex", legal_last_name="applicant"), same_client=True)["name_match"]
    monkeypatch.setattr(owner_credit_review, "lock_review_sources", AsyncMock(return_value=[owner]))
    actor = SimpleNamespace(id=uuid4())
    payload = FileOwnerReview(expected_fingerprint=read.review_fingerprint, confirmed=True, reason="Checked the ownership schedule")
    with pytest.raises(HTTPException) as rejected:
        await owner_credit_review.confirm_owner(db, profile, owner.id, payload, actor)
    assert rejected.value.status_code == 422 and owner.backfill_needs_review
    with pytest.raises(HTTPException):
        await routes._mint_credit_invite(db, profile, owner, user=actor, channel="none", request=None)
    with pytest.raises(HTTPException):
        await owner_statements.mint_link(db, profile, owner, user=actor, label="Statement")
    with pytest.raises(HTTPException):
        routes._validate_owner_name_edit(owner, {"first_name": "Jordan"})
    patch = FileOwnerPatch(first_name="Jordan", last_name="Reyes").model_dump(exclude_unset=True)
    routes._validate_owner_name_edit(owner, patch)
    owner.first_name, owner.last_name = patch["first_name"], patch["last_name"]
    assert credit_requirement_sync.owner_review_fingerprint(owner) != read.review_fingerprint
    assert not (await profiles.verification_state(db, profile)).ready_for_step_2
    owner.backfill_needs_review = False
    assert (await profiles.verification_state(db, profile)).ready_for_step_2


@pytest.mark.asyncio
async def test_regular_seed_never_invents_a_missing_part_or_uses_the_business_name():
    profile = SimpleNamespace(id=uuid4(), dealer_id=None, client_id=None)
    intake = SimpleNamespace(business_name="Garden Center", email=None, phone=None)
    saved = []
    db = SimpleNamespace(execute=AsyncMock(return_value=SimpleNamespace(scalar_one=lambda: 0)), add=saved.append)
    for name in ("UltraFlex applicant", "Casey", "Garden Center", "Owner Unknown", "Business LLC"):
        intake.full_name = name
        await profiles._seed_primary_owner(db, profile, intake=intake)
    assert not saved
    intake.full_name = "Linh Trần"
    await profiles._seed_primary_owner(db, profile, intake=intake)
    assert len(saved) == 1 and isinstance(saved[0], ApplicationOwner)
    assert saved[0].full_name == intake.full_name and saved[0].backfill_needs_review
