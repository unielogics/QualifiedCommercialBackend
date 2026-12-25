"""Additive diagnostic legal form, persisted separately from financial routing."""

import copy
import hashlib
import json
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from fastapi import HTTPException
from pydantic import ValidationError
from sqlalchemy import func, select
from starlette.requests import Request

from app.enums import Role
from app.models.application_profile import ApplicationProfile
from app.models.bucket import Bucket
from app.models.client import Client
from app.models.public_underwriting_intake import PublicUnderwritingIntake
from app.models.user import User
from app.routers import dealer_ai_intake as core
from app.routers.dealer_ai_intake_routes import client as routes
from app.schemas.capital_readiness import CapitalReadinessRead
from app.tests._business_profile_fixture import APPLICATION_START_DETAILS, BUSINESS_PROFILE
from app.tests._sqlite_schema import sqlite_session, sqlite_template

LEGAL_STRUCTURES = (
    "llc",
    "s_corp",
    "c_corp",
    "sole_proprietor",
    "partnership",
    "nonprofit",
    "other",
    "unknown",
    "",
)


def diagnostic(**answer_changes):
    return {
        "version": 1,
        "source": "capital_readiness_diagnostic",
        "verification_status": "self_reported_unverified",
        "locale": "en",
        "answers": {
            "businessType": "main_street",
            "years": "over_2",
            "revenue": "1000000",
            "grossProfit": "180000",
            "netIncome": "50000",
            **answer_changes,
        },
        "result": {"band": "ready_soon", "score": 90, "coverage": 75},
    }


def claim(**answer_changes):
    return core.CapitalReadinessClaimRequest.model_validate(
        {
            **BUSINESS_PROFILE,
            **APPLICATION_START_DETAILS,
            "idempotency_key": uuid4(),
            "business_name": "Synthetic Diagnostic Company",
            "phone": "2025550123",
            "full_name": "Synthetic Applicant",
            "terms_accepted": True,
            "privacy_accepted": True,
            "capital_readiness_diagnostic": diagnostic(**answer_changes),
        }
    )


def request():
    return Request({"type": "http", "headers": [], "client": ("192.0.2.10", 443)})


@pytest.mark.parametrize("structure", LEGAL_STRUCTURES)
@pytest.mark.parametrize("business_type", ["dealer", "main_street", "real_estate"])
def test_legal_form_roundtrips_without_changing_financial_model(structure, business_type):
    value = core.CapitalReadinessDiagnostic.model_validate(
        diagnostic(businessType=business_type, legalStructure=structure)
    )
    encoded = value.model_dump(mode="json", by_alias=True)
    assert encoded["answers"]["legalStructure"] == structure
    assert encoded["answers"]["businessType"] == business_type
    assert "legal_structure" not in encoded["answers"]
    assert core.CapitalReadinessDiagnostic.model_validate(encoded) == value


def test_old_version_one_answers_and_python_field_name_remain_supported():
    old = core.CapitalReadinessDiagnostic.model_validate(diagnostic())
    assert old.version == 1 and old.answers.legal_structure == ""
    assert not core.CapitalReadinessDiagnosticAnswers.model_fields["legal_structure"].is_required()
    assert (
        core.CapitalReadinessDiagnosticAnswers(legal_structure="s_corp").legal_structure == "s_corp"
    )


@pytest.mark.parametrize(
    "model,business_type",
    [
        (core.DealerIntakeStart, "dealer"),
        (core.FundingReviewStart, "real_estate"),
        (core.AdminLeadCreate, "main_street"),
    ],
)
def test_every_diagnostic_receiver_keeps_the_typed_wire_alias(model, business_type):
    received = model.model_validate(
        {
            **BUSINESS_PROFILE,
            **APPLICATION_START_DETAILS,
            "full_name": "Synthetic Applicant",
            "email": "synthetic-readiness@example.com",
            "phone": "2025550123",
            "secure_room_pin": "729518",
            "terms_accepted": True,
            "privacy_accepted": True,
            "capital_readiness_diagnostic": diagnostic(
                businessType=business_type, legalStructure="c_corp"
            ),
        }
    )
    kept = received.capital_readiness_diagnostic.model_dump(mode="json", by_alias=True)
    assert kept["answers"]["legalStructure"] == "c_corp"
    assert kept["answers"]["businessType"] == business_type
    assert kept["verification_status"] == "self_reported_unverified"


@pytest.mark.parametrize("invalid", [None, "corporation", "LLC", "dealer", "real_estate", 1, {}])
def test_unknown_legal_values_are_refused_without_reinterpreting_business_type(invalid):
    with pytest.raises(ValidationError):
        core.CapitalReadinessDiagnostic.model_validate(diagnostic(legalStructure=invalid))
    with pytest.raises(ValidationError):
        core.CapitalReadinessDiagnostic.model_validate(diagnostic(businessType="llc"))


@pytest.fixture(scope="module")
def database(tmp_path_factory):
    return sqlite_template(tmp_path_factory, "readiness_legal_structure")


@pytest.fixture
async def db(database, tmp_path, monkeypatch):
    async with sqlite_session(database, tmp_path) as session:
        # Keep the claim's actual database/idempotency/profile logic. Isolate
        # unrelated room provisioning, communications and score computation.
        monkeypatch.setattr(routes, "_claim_room_pin", AsyncMock(return_value=SimpleNamespace()))
        monkeypatch.setattr(core.client_room, "passcode_needs_setup", lambda link: False)
        monkeypatch.setattr(routes.onboarding_consent, "record_choices", AsyncMock())
        monkeypatch.setattr(routes.onboarding_consent, "enroll_intake", AsyncMock())

        async def recompute(db, profile, **kwargs):
            now = datetime.now(UTC)
            return CapitalReadinessRead(
                id=uuid4(),
                profile_id=profile.id,
                snapshot_version=1,
                policy_key="qc_lending_margin_v1",
                policy_version=1,
                evidence_fingerprint="a" * 64,
                as_of=now,
                created_at=now,
                review_status="provisional",
                band="insufficient_evidence",
                evidence_coverage_pct=0,
                confidence_pct=35,
            )

        monkeypatch.setattr(core.capital_readiness_service, "recompute", recompute)
        monkeypatch.setattr(
            core.capital_readiness_service, "read_snapshot", lambda row, **kwargs: row
        )
        yield session


async def owner(db):
    user = User(
        email="synthetic-readiness@example.com", name="Synthetic Applicant", role=Role.CLIENT
    )
    db.add(user)
    await db.flush()
    person = Client(user_id=user.id, name=user.name, email=user.email)
    db.add(person)
    await db.flush()
    return user, person


async def saved_intake(db, person, raw):
    bucket = Bucket(name="Synthetic Diagnostic Company", bucket_type="main_street_intake")
    db.add(bucket)
    await db.flush()
    intake = PublicUnderwritingIntake(
        client_id=person.id,
        bucket_id=bucket.id,
        variant=core.MAIN_STREET_VARIANT,
        token_hash=str(uuid4()),
        full_name=person.name,
        email=person.email,
        business_name="Synthetic Diagnostic Company",
        intake_state={"capital_readiness_diagnostic": raw},
    )
    db.add(intake)
    await db.flush()
    return intake


async def test_new_claim_keeps_legal_form_in_intake_and_profile_json_and_hashes_changes(
    db, monkeypatch
):
    user, person = await owner(db)
    payload = claim(legalStructure="llc")

    async def create(values, **kwargs):
        assert values.variant == "main_street" and kwargs["commit"] is False
        # The existing generic writer serializes the typed diagnostic by alias;
        # no field-specific legal-structure persistence or entity rewrite exists.
        intake = await saved_intake(
            db, person, values.capital_readiness_diagnostic.model_dump(mode="json", by_alias=True)
        )
        return SimpleNamespace(intake=SimpleNamespace(id=intake.id))

    create_lead = AsyncMock(side_effect=create)
    monkeypatch.setattr(core, "_create_admin_ai_lead_core", create_lead)
    first = await routes.claim_capital_readiness_diagnostic(payload, request(), user, db)
    assert first.created is True
    intake = await db.get(PublicUnderwritingIntake, first.intake_id)
    evidence = intake.intake_state["capital_readiness_claim"]
    assert evidence["terms_version"] == routes.user_acknowledgment.TERMS_VERSION
    assert evidence["privacy_version"] == routes.user_acknowledgment.PRIVACY_VERSION
    profile = await db.get(ApplicationProfile, first.profile_id)
    assert intake.intake_state["capital_readiness_diagnostic"]["answers"]["legalStructure"] == "llc"
    assert profile.self_reported_readiness_diagnostic["answers"]["legalStructure"] == "llc"
    assert profile.vertical == "main_street" and profile.entity_type is None
    replay = await routes.claim_capital_readiness_diagnostic(payload, request(), user, db)
    assert replay.created is False and replay.intake_id == first.intake_id
    assert create_lead.await_count == 1
    changed = core.CapitalReadinessClaimRequest.model_validate(
        {
            **payload.model_dump(mode="json"),
            "capital_readiness_diagnostic": diagnostic(legalStructure="c_corp"),
        }
    )
    with pytest.raises(HTTPException) as error:
        await routes.claim_capital_readiness_diagnostic(changed, request(), user, db)
    assert error.value.status_code == 409
    assert await db.scalar(select(func.count()).select_from(PublicUnderwritingIntake)) == 1
    await db.refresh(profile)
    assert profile.self_reported_readiness_diagnostic["answers"]["legalStructure"] == "llc"


@pytest.mark.parametrize("explicit_blank", [False, True])
@pytest.mark.parametrize("email_marketing", [False, True])
async def test_legacy_same_key_replays_with_original_hash_and_no_historical_rewrite(
    db, monkeypatch, explicit_blank, email_marketing
):
    user, person = await owner(db)
    payload = claim(**({"legalStructure": ""} if explicit_blank else {}))
    payload.email_marketing_consent = email_marketing
    # Emulate the exact pre-field serializer, including its existing defaults.
    old_values = payload.model_dump(
        mode="json",
        exclude={"secure_room_pin"}
        if email_marketing
        else {"secure_room_pin", "email_marketing_consent"},
    )
    old_values["terms_version"] = old_values["privacy_version"] = "2026-05-19"
    old_values["capital_readiness_diagnostic"]["answers"].pop("legal_structure")
    old_hash = hashlib.sha256(
        json.dumps(old_values, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    old_diagnostic = payload.capital_readiness_diagnostic.model_dump(mode="json", by_alias=True)
    old_diagnostic["answers"].pop("legalStructure")
    intake = await saved_intake(db, person, old_diagnostic)
    intake.intake_state = {
        **intake.intake_state,
        "capital_readiness_claim": {
            "idempotency_key": str(payload.idempotency_key),
            "request_hash": old_hash,
        },
    }
    await db.commit()
    create_lead = AsyncMock(
        side_effect=AssertionError("Legacy replay must not create another file")
    )
    monkeypatch.setattr(core, "_create_admin_ai_lead_core", create_lead)
    replay = await routes.claim_capital_readiness_diagnostic(payload, request(), user, db)
    assert replay.created is False and replay.intake_id == intake.id
    await db.refresh(intake)
    assert intake.intake_state["capital_readiness_claim"]["request_hash"] == old_hash
    assert "legalStructure" not in intake.intake_state["capital_readiness_diagnostic"]["answers"]
    assert await db.scalar(select(func.count()).select_from(PublicUnderwritingIntake)) == 1
    changed = payload.model_copy(update={"intent": "working_capital"})
    with pytest.raises(HTTPException) as error:
        await routes.claim_capital_readiness_diagnostic(changed, request(), user, db)
    assert error.value.status_code == 409  # Other fields/defaults still bind the retry.
    create_lead.assert_not_awaited()


@pytest.mark.parametrize(
    "business_type,vertical", [("main_street", "main_street"), ("real_estate", "real_estate")]
)
async def test_self_reported_legal_form_never_overwrites_canonical_entity_or_vertical(
    db, business_type, vertical
):
    _user, person = await owner(db)
    raw = diagnostic(businessType=business_type, legalStructure="s_corp")
    intake = await saved_intake(db, person, copy.deepcopy(raw))
    profile = ApplicationProfile(
        intake_id=intake.id,
        client_id=person.id,
        primary_bucket_id=intake.bucket_id,
        vertical=vertical,
        entity_type="partnership",
    )
    db.add(profile)
    await db.flush()
    result = await core.profiles_service.provision_profile_for_intake(db, intake)
    await db.commit()
    await db.refresh(profile)
    assert (
        result.id == profile.id
        and profile.entity_type == "partnership"
        and profile.vertical == vertical
    )
    assert profile.self_reported_readiness_diagnostic["answers"]["legalStructure"] == "s_corp"
