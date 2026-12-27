import copy
import json
from datetime import UTC, date, datetime
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import jwt
import pytest
from fastapi import HTTPException
from httpx import ASGITransport, AsyncClient
from pydantic import SecretStr, ValidationError
from sqlalchemy import select

from app.models.application_profile import (
    ApplicationExtractedFact,
    ApplicationOwner,
    ApplicationProfile,
)
from app.models.bucket import Bucket, BucketFile, BucketFileAnalysis
from app.schemas.business_ein import BusinessEinRead
from app.schemas.quidity_submission import QuidityCapture
from app.services import business_ein, quidity_client
from app.services import quidity_prefill as prefill
from app.services import quidity_submissions as service
from app.tests import test_quidity_submissions as helpers

application = helpers.public_application
public_app, public_form = helpers.public_app, helpers.public_form
database, db = helpers.database, helpers.db


def two_owners(*, capture=None):
    data = copy.deepcopy(capture) if capture is not None else application()
    data["owners"][0]["ownership_percentage"] = 60
    other = {
        **copy.deepcopy(data["owners"][0]),
        "first_name": "Morgan",
        "last_name": "Lane",
        "ownership_percentage": 40,
        "email": "second@example.com",
    }
    other.pop("ssn")
    other.pop("date_of_birth")
    data["owners"].append(other)
    data["sole_twenty_percent_owner"] = False
    return data


def source(facts, *, classification="other", identity=None, content="a" * 64):
    identifier = identity or uuid4()
    file = SimpleNamespace(id=identifier, content_hash=content)
    analysis = SimpleNamespace(
        id=uuid4(), analysis={"key_facts": facts}, classification=classification, confidence="high"
    )
    return file, analysis


def test_capture_accounts_for_every_owner_without_secondary_identity_or_invented_share():
    data = two_owners()
    capture = QuidityCapture.model_validate(data)
    assert (
        len(capture.owners) == 2
        and capture.owners[1].ssn is None
        and capture.owners[1].date_of_birth is None
    )
    wire, readiness = service.vendor_projection(capture.wire())
    assert wire is None and {"owners.1.ssn", "owners.1.date_of_birth"} <= set(
        readiness["vendor_missing_fields"]
    )
    assert "ssn_ref" not in json.dumps(capture.wire())
    minority_primary = two_owners()
    minority_primary["owners"][0]["ownership_percentage"] = 10
    minority_primary["owners"][1]["ownership_percentage"] = 90
    assert QuidityCapture.model_validate(minority_primary).owners[0].ownership_percentage == 10
    for share in (39, 41):
        bad = two_owners()
        bad["owners"][1]["ownership_percentage"] = share
        with pytest.raises(ValidationError, match="exactly 100"):
            QuidityCapture.model_validate(bad)
    bad = two_owners()
    bad["sole_twenty_percent_owner"] = True
    with pytest.raises(ValidationError, match="20% ownership"):
        QuidityCapture.model_validate(bad)
    many = application()
    many["owners"] = [
        {**copy.deepcopy(many["owners"][0]), "first_name": name, "ownership_percentage": 25}
        for name in ("First", "Second", "Third", "Fourth")
    ]
    for owner in many["owners"][1:]:
        owner.pop("ssn")
        owner.pop("date_of_birth")
    capture = QuidityCapture.model_validate(many)
    wire, readiness = service.vendor_projection(capture.wire())
    assert wire is None and "owners" in readiness["vendor_missing_fields"]
    assert len(capture.owners) == 4


@pytest.mark.asyncio
async def test_new_public_capture_is_canonical_and_reopens_encrypted_identity_without_dispatch(
    db, monkeypatch
):
    from app.tests.test_small_business_catalog_seed import migrate

    await db.run_sync(migrate)
    await db.commit()
    send = AsyncMock()
    monkeypatch.setattr(quidity_client, "create_application", send)
    payload = public_form()
    payload["quidity_application"] = two_owners(capture=payload["quidity_application"])
    app = public_app(db, monkeypatch)
    async with AsyncClient(transport=ASGITransport(app), base_url="http://test") as browser:
        response = await browser.post("/public/small-business-loans/reviews", json=payload)
    assert response.status_code == 201, response.text
    receipt = response.json()["quidity_submission"]
    assert receipt["status"] == "pending_completion" and receipt["attempts"] == 0
    send.assert_not_awaited()
    profile = await db.scalar(select(ApplicationProfile))
    people = list(
        await db.scalars(select(ApplicationOwner).where(ApplicationOwner.profile_id == profile.id))
    )
    assert len(people) == 2 and sum(person.ownership_pct for person in people) == 100
    assert all(person.dob is None and person.street is None for person in people)
    view = await service.state(db, profile)
    primary = view["draft"]["owners"][0]
    assert (
        primary["date_of_birth"] == "1980-01-01"
        and primary["home_address"]["line1"] == "10 Private Home Lane"
    )
    assert (
        primary["ssn"] == ""
        and primary["ssn_on_file"]
        and primary["ssn_ref"]
        and primary["ssn_last_four"] == "6789"
    )
    assert "123456789" not in json.dumps(view["draft"]["owners"])
    assert (
        view["draft"]["business"]["tax_id"] == "12-3456789"
    )  # EIN is authorized by the existing guarded read convention.
    assert {"owners.1.ssn", "owners.1.date_of_birth"} <= set(view["vendor_missing_fields"])
    original = await service.latest(db, profile.id)
    original_hash = original.payload_hash
    capture = QuidityCapture.model_validate(prefill.capture_fields(view["draft"]))
    resolved = await service.resolve_capture(db, profile, capture)
    assert resolved.owners[0].ssn.get_secret_value() == "123456789"
    assert (
        await service.enqueue(db, profile, resolved, source="underwriting_action")
    ).payload_hash == original_hash
    await db.commit()
    await service.drain_pending()
    send.assert_not_awaited()
    # Current application ownership/amount corrections win over the old capture.
    for person in people:
        person.ownership_pct = Decimal("70") if person.is_primary else Decimal("30")
    profile.current_funding_request = {"requested_amount": "30000.00"}
    await db.commit()
    current = await service.state(db, profile)
    assert [owner["ownership_percentage"] for owner in current["draft"]["owners"]] == [70, 30]
    assert current["draft"]["loan"]["amount_requested"] == 30000
    assert (await service.latest(db, profile.id)).payload_hash == original_hash
    assert current["draft"]["owners"][0]["ssn_on_file"]


@pytest.mark.asyncio
async def test_public_company_details_and_ein_are_normal_file_data_and_all_owners_remain_visible(
    db, monkeypatch
):
    from app.models.public_underwriting_intake import PublicUnderwritingIntake
    from app.services import application_profiles, business_profile
    from app.tests.test_small_business_catalog_seed import migrate

    await db.run_sync(migrate)
    await db.commit()
    payload = public_form()
    capture = two_owners(capture=payload["quidity_application"])
    capture["owners"][0]["ownership_percentage"] = 50
    secondary = copy.deepcopy(capture["owners"][1])
    capture["owners"] = [
        capture["owners"][0],
        *[
            {
                **secondary,
                "first_name": name,
                "email": f"{name.lower()}@example.com",
                "ownership_percentage": 10,
            }
            for name in ("Second", "Third", "Fourth", "Fifth", "Sixth")
        ],
    ]
    capture["sole_twenty_percent_owner"] = True
    capture["business"]["address"]["line2"] = "Suite 10"
    payload["quidity_application"] = capture
    send = AsyncMock()
    monkeypatch.setattr(quidity_client, "create_application", send)
    async with AsyncClient(
        transport=ASGITransport(public_app(db, monkeypatch)), base_url="http://test"
    ) as browser:
        response = await browser.post("/public/small-business-loans/reviews", json=payload)
    assert response.status_code == 201, response.text
    assert response.json()["quidity_submission"]["status"] == "pending_completion"
    profile = await db.scalar(select(ApplicationProfile))
    intake = await db.get(PublicUnderwritingIntake, profile.intake_id)
    company = business_profile.of_intake(intake)
    assert company["street"] == "100 Example Street, Suite 10"
    assert company["city"] == "Austin" and company["state"] == "TX" and company["zip"] == "78701"
    assert company["business_phone"] == "2025550104"
    assert company["description"] == "Engineering services"
    draft_address = (await service.state(db, profile))["draft"]["business"]["address"]
    assert draft_address["line1"] == "100 Example Street" and draft_address["line2"] == "Suite 10"
    assert (await business_ein.read(db, profile)).ein == "12-3456789"
    assert "tax_id" not in json.dumps(intake.intake_state)
    assert "10 Private Home Lane" not in json.dumps(intake.intake_state)
    assert len(await application_profiles.owner_rows(db, profile)) == 6
    assert len(await application_profiles.owner_reads_current(db, profile)) == 6
    send.assert_not_awaited()
    # Explicit staff corrections and clears retain precedence over the applicant's declaration.
    manual = ApplicationExtractedFact(
        profile_id=profile.id,
        field_key=business_ein.FIELD,
        extraction_method=business_ein.MANUAL_METHOD,
        status="accepted",
        value={"value": "98-7654321"},
        reviewed_at=datetime.now(UTC),
    )
    db.add(manual)
    await db.flush()
    assert (await business_ein.read(db, profile)).ein == "98-7654321"
    manual.value = {"value": None}
    await db.flush()
    assert (await business_ein.read(db, profile)).ein is None
    assert (await service.state(db, profile))["draft"]["business"]["tax_id"] == ""


@pytest.mark.asyncio
async def test_duplicate_public_owner_emails_return_safe_validation_before_file_creation(
    db, monkeypatch
):
    from sqlalchemy import func

    from app.models.client import Client
    from app.models.public_underwriting_intake import PublicUnderwritingIntake
    from app.models.quidity_submission import QuiditySubmission

    payload = public_form()
    payload["quidity_application"] = two_owners(capture=payload["quidity_application"])
    payload["quidity_application"]["owners"][1]["email"] = "TEST@example.com"
    # The private/manual vendor capture contract remains unchanged.
    assert len(QuidityCapture.model_validate(payload["quidity_application"]).owners) == 2
    send = AsyncMock()
    monkeypatch.setattr(quidity_client, "create_application", send)
    async with AsyncClient(
        transport=ASGITransport(public_app(db, monkeypatch)), base_url="http://test"
    ) as browser:
        response = await browser.post("/public/small-business-loans/reviews", json=payload)
    assert response.status_code == 422 and "own personal email address" in response.text
    assert "123-45-6789" not in response.text and '"input"' not in response.text
    for model in (
        Client,
        Bucket,
        PublicUnderwritingIntake,
        ApplicationProfile,
        ApplicationOwner,
        QuiditySubmission,
    ):
        assert await db.scalar(select(func.count()).select_from(model)) == 0
    send.assert_not_awaited()


def test_document_identity_requires_own_business_ein_named_owner_and_independent_last_four():
    draft = application()
    draft["business"]["entity_type"] = ""
    for owner in draft["owners"]:
        owner["ssn"] = ""
    contract = source(
        {
            "merchant_legal_name": "Synthetic Test Company",
            "ein": "12-3456789",
            "guarantor_name": "Avery Middle Reed",
            "guarantor_ssn": "123-45-6789",
            "merchant_address": "100 Example Street, Austin, TX 78701",
            "entity_type": "Corporation",
        }
    )
    tax = source(
        {
            "entity": "Synthetic Test Company",
            "ein": "12-3456789",
            "shareholder_ssn_last4": "6789",
            "gross_receipts": "500,000",
            "tax_year": "2025",
        },
        classification="tax_return",
    )
    result = prefill.Prefill(copy.deepcopy(draft))
    eligible = prefill.document_fields(
        "Synthetic Test Company", "123456789", [contract, tax], result
    )
    prefill.document_identifiers(result, eligible, "123456789")
    assert (
        len(result.identifiers) == 1
        and result.identifiers[0].value.get_secret_value() == "123456789"
    )
    assert result.sources["business.entity_type"]["kind"] == "document"
    wrong = source(
        {**contract[1].analysis["key_facts"], "merchant_legal_name": "Different Company"}
    )
    result = prefill.Prefill(copy.deepcopy(draft))
    eligible = prefill.document_fields("Synthetic Test Company", "123456789", [wrong, tax], result)
    prefill.document_identifiers(result, eligible, "123456789")
    assert not result.identifiers
    for bad in ({"guarantor_name": "Wrong Person"}, {"ein": "99-9999999"}):
        wrong = source({**contract[1].analysis["key_facts"], **bad})
        result = prefill.Prefill(copy.deepcopy(draft))
        eligible = prefill.document_fields(
            "Synthetic Test Company", "123456789", [wrong, tax], result
        )
        prefill.document_identifiers(result, eligible, "123456789")
        assert not result.identifiers
    result = prefill.Prefill(copy.deepcopy(draft))
    eligible = prefill.document_fields("Synthetic Test Company", "123456789", [contract], result)
    prefill.document_identifiers(result, eligible, "123456789")
    assert not result.identifiers


def test_conflicting_documents_never_choose_missing_values_and_explicit_license_is_owner_scoped():
    draft = application()
    draft["business"]["address"] = {"line1": "", "city": "", "state": "", "zip": ""}
    draft["owners"][0]["date_of_birth"] = ""
    draft["owners"][0]["home_address"] = {"line1": "", "city": "", "state": "", "zip": ""}
    first = source(
        {
            "merchant_legal_name": "Synthetic Test Company",
            "ein": "12-3456789",
            "merchant_address": "100 Example Street, Austin, TX 78701",
        }
    )
    second = source(
        {
            "merchant_legal_name": "Synthetic Test Company",
            "ein": "12-3456789",
            "merchant_address": "200 Different Street, Austin, TX 78701",
        }
    )
    result = prefill.Prefill(draft)
    prefill.document_fields("Synthetic Test Company", "123456789", [first, second], result)
    assert result.draft["business"]["address"]["line1"] == ""
    assert any(item["field"] == "business.address.line1" for item in result.conflicts)
    wrong = source(
        {
            "full_name": "Different Person",
            "date_of_birth": "1980-01-01",
            "address": "10 Home Road, Austin, TX 78701",
        },
        classification="identity",
    )
    prefill.owner_document_fields(result, [wrong], [])
    assert result.draft["owners"][0]["date_of_birth"] == ""
    right = source(
        {
            "full_name": "Avery Middle Reed",
            "date_of_birth": "1980-01-01",
            "address": "10 Home Road, Austin, TX 78701",
        },
        classification="identity",
    )
    prefill.owner_document_fields(result, [right], [])
    assert result.draft["owners"][0]["date_of_birth"] == "1980-01-01"
    assert result.draft["owners"][0]["home_address"]["line1"] == "10 Home Road"


@pytest.mark.asyncio
async def test_ssn_references_are_profile_owner_source_and_environment_bound(db, monkeypatch):
    profile = ApplicationProfile(vertical="main_street")
    other = ApplicationProfile(vertical="main_street")
    db.add_all([profile, other])
    await db.commit()
    draft = application()
    candidate = prefill.Identifier(
        prefill.person_key("Avery", "Reed"),
        SecretStr("123456789"),
        prefill.metadata("document", "Current matched source"),
        {"file_id": str(uuid4()), "hash": "a" * 64},
    )
    result = prefill.Prefill(draft, identifiers=[candidate])
    prefill.attach_references(profile, result)
    token = result.draft["owners"][0]["ssn_ref"]
    assert "123456789" not in token and "123456789" not in json.dumps(result.draft)
    capture = QuidityCapture.model_validate(prefill.capture_fields(result.draft))
    resolved = prefill.resolve_references(profile, capture, result)
    assert resolved.owners[0].ssn.get_secret_value() == "123456789"
    outbound, ready = service.vendor_projection(
        {**resolved.wire(), "external_reference_id": "QC-test"}
    )
    assert (
        ready["ready"]
        and "ssn_ref" not in json.dumps(outbound)
        and "sole_twenty_percent_owner" not in outbound
    )
    with pytest.raises(HTTPException, match="reference changed"):
        prefill.resolve_references(other, capture, result)
    capture.owners[0].first_name = "Different"
    with pytest.raises(HTTPException, match="reference changed"):
        prefill.resolve_references(profile, capture, result)
    capture.owners[0].first_name = "Avery"
    candidate.proof["hash"] = "b" * 64
    with pytest.raises(HTTPException, match="reference changed"):
        prefill.resolve_references(profile, capture, result)
    candidate.proof["hash"] = "a" * 64
    monkeypatch.setattr(quidity_client, "environment", lambda: "live")
    with pytest.raises(HTTPException, match="reference changed"):
        prefill.resolve_references(profile, capture, result)
    monkeypatch.setattr(quidity_client, "environment", lambda: "sandbox")
    claims = jwt.decode(token, prefill.signing_key(), algorithms=["HS256"], audience="quidity")
    claims["exp"] = 1
    expired = jwt.encode(claims, prefill.signing_key(), algorithm="HS256")
    capture.owners[0].ssn_ref = expired
    with pytest.raises(HTTPException, match="reference changed"):
        prefill.resolve_references(profile, capture, result)


def test_known_secondary_identity_is_reused_server_side_without_reentry_or_browser_secrets():
    saved = two_owners()
    saved["owners"][1]["date_of_birth"] = "1985-02-02"
    saved["owners"][1]["ssn"] = "987654321"
    candidate = prefill.Identifier(
        prefill.person_key("Morgan", "Lane"),
        SecretStr("987654321"),
        prefill.metadata("document", "Current matched source"),
        {"file_id": str(uuid4()), "hash": "a" * 64},
    )
    result = prefill.Prefill(saved, identifiers=[candidate])
    capture = QuidityCapture.model_validate(two_owners())
    resolved = prefill.resolve_references(SimpleNamespace(id=uuid4()), capture, result)
    assert resolved.owners[1].ssn.get_secret_value() == "987654321"
    assert resolved.owners[1].date_of_birth.isoformat() == "1985-02-02"
    assert service.vendor_projection(resolved.wire())[1]["ready"]
    unknown = prefill.resolve_references(
        SimpleNamespace(id=uuid4()), capture, prefill.Prefill(two_owners())
    )
    assert unknown.owners[1].ssn is None and unknown.owners[1].date_of_birth is None


def test_synthetic_or_cross_environment_snapshot_is_never_an_application_fallback(monkeypatch):
    row = SimpleNamespace(
        environment="sandbox", consent={"source": "operator_requested_sandbox_test"}
    )
    assert not prefill.snapshot_eligible(row, application())
    row.consent = {"source": "public_fast_working_capital"}
    data = application()
    data["loan"]["comments"] = "Synthetic sandbox test data only"
    assert not prefill.snapshot_eligible(row, data)
    monkeypatch.setattr(quidity_client, "environment", lambda: "live")
    assert not prefill.snapshot_eligible(row, application())


@pytest.mark.asyncio
async def test_current_ein_conflict_cannot_be_filled_by_a_saved_snapshot(db, monkeypatch):
    profile = ApplicationProfile(vertical="main_street")
    db.add(profile)
    await db.flush()
    capture = QuidityCapture.model_validate(application())
    await service.enqueue(db, profile, capture, source="public_fast_working_capital")
    await db.commit()
    monkeypatch.setattr(
        business_ein, "read", AsyncMock(return_value=BusinessEinRead(conflict=True))
    )
    view = await service.state(db, profile)
    assert view["draft"]["business"]["tax_id"] == ""
    assert any(item["field"] == "business.tax_id" for item in view["conflicts"])


async def file_on(
    db, bucket, facts, *, classification="other", content="a" * 64, status="completed"
):
    file = BucketFile(
        bucket_id=bucket.id,
        file_name="Synthetic current source.pdf",
        s3_key="synthetic/current-source.pdf",
        content_hash=content,
    )
    db.add(file)
    await db.flush()
    analysis = BucketFileAnalysis(
        bucket_id=bucket.id,
        bucket_file_id=file.id,
        content_hash=content,
        status=status,
        classification=classification,
        confidence="high",
        analysis={"key_facts": facts},
    )
    db.add(analysis)
    await db.flush()
    return file, analysis


async def canonical_profile(db):
    bucket = Bucket(name="Synthetic Test Company", bucket_type="main_street_intake")
    db.add(bucket)
    await db.flush()
    profile = ApplicationProfile(primary_bucket_id=bucket.id, vertical="main_street")
    db.add(profile)
    await db.flush()
    owner = ApplicationOwner(
        profile_id=profile.id,
        first_name="Avery",
        last_name="Reed",
        ownership_pct=100,
        is_primary=True,
        phone="2025550104",
        email="test@example.com",
        dob=date(1980, 1, 1),
        street="10 Home Road",
        city="Austin",
        state="TX",
        zip="78701",
    )
    db.add(owner)
    db.add(
        ApplicationExtractedFact(
            profile_id=profile.id,
            field_key=business_ein.FIELD,
            extraction_method=business_ein.MANUAL_METHOD,
            status="accepted",
            value={"value": "12-3456789"},
            normalized_value="12-3456789",
            reviewed_at=datetime.now(UTC),
        )
    )
    await db.flush()
    return profile, bucket, owner


@pytest.mark.asyncio
async def test_actual_current_source_acl_hash_completion_and_revocation(db):
    profile, bucket, _ = await canonical_profile(db)
    foreign = Bucket(name="Different Company", bucket_type="main_street_intake")
    db.add(foreign)
    await db.flush()
    contract, _ = await file_on(
        db,
        bucket,
        {
            "merchant_legal_name": "Synthetic Test Company",
            "ein": "12-3456789",
            "guarantor_name": "Avery Middle Reed",
            "guarantor_ssn": "123-45-6789",
        },
    )
    await file_on(
        db,
        bucket,
        {"entity": "Synthetic Test Company", "ein": "12-3456789", "shareholder_ssn_last4": "6789"},
        classification="tax_return",
        content="b" * 64,
    )
    wrong, _ = await file_on(
        db,
        foreign,
        {
            "merchant_legal_name": "Synthetic Test Company",
            "ein": "12-3456789",
            "guarantor_name": "Avery Reed",
            "guarantor_ssn": "987654321",
        },
    )
    pending, _ = await file_on(db, bucket, {}, content="c" * 64, status="pending")
    stale, _ = await file_on(db, bucket, {}, content="d" * 64)
    stale.content_hash = "e" * 64
    deleted, _ = await file_on(db, bucket, {}, content="f" * 64)
    deleted.deleted_at = datetime.now(UTC)
    await db.commit()
    sources = await prefill.current_sources(db, profile)
    ids = {file.id for file, _ in sources}
    assert contract.id in ids and not {wrong.id, pending.id, stale.id, deleted.id} & ids
    view = await service.state(db, profile)
    assert view["draft"]["owners"][0]["ssn_on_file"]
    values = application()
    values["owners"][0].pop("ssn")
    values["owners"][0]["ssn_ref"] = view["draft"]["owners"][0]["ssn_ref"]
    capture = QuidityCapture.model_validate(values)
    assert (await service.resolve_capture(db, profile, capture)).owners[
        0
    ].ssn.get_secret_value() == "123456789"
    contract.content_hash = "0" * 64
    await db.commit()
    with pytest.raises(HTTPException, match="reference changed"):
        await service.resolve_capture(db, profile, capture)
    assert not (await service.state(db, profile))["draft"]["owners"][0]["ssn_on_file"]


@pytest.mark.asyncio
async def test_legacy_labels_are_not_editable_names_or_identity_references(db):
    profile, _, owner = await canonical_profile(db)
    owner.first_name, owner.last_name = "UltraFlex", "applicant"
    old = application()
    for person in (old["contact"], old["owners"][0]):
        person.update(first_name="UltraFlex", last_name="applicant")
    row = await service.enqueue(
        db, profile, QuidityCapture.model_validate(old), source="public_fast_working_capital"
    )
    await db.commit()
    view = await service.state(db, profile)
    draft = view["draft"]
    for person in (draft["contact"], draft["owners"][0]):
        assert person["first_name"] == person["last_name"] == ""
    editable = draft["owners"][0]
    assert not editable["ssn_on_file"] and not editable["ssn_ref"] and not editable["ssn_last_four"]
    assert editable["ownership_percentage"] == 100 and editable["owner_id"] == str(owner.id)
    assert "owners.0.first_name" in view["missing_fields"]
    assert owner.first_name == "UltraFlex" and owner.last_name == "applicant"
    assert (await service.latest(db, profile.id)).id == row.id


@pytest.mark.asyncio
async def test_archived_canonical_owner_is_not_resurrected_from_protected_capture(db):
    profile, _, owner = await canonical_profile(db)
    await service.enqueue(
        db,
        profile,
        QuidityCapture.model_validate(application()),
        source="public_fast_working_capital",
    )
    await db.commit()
    view = await service.state(db, profile)
    capture = QuidityCapture.model_validate(prefill.capture_fields(view["draft"]))
    assert capture.owners[0].ssn_ref
    owner.archived_at = datetime.now(UTC)
    await db.commit()
    assert (await service.state(db, profile))["draft"]["owners"] == []
    with pytest.raises(HTTPException, match="reference changed"):
        await service.resolve_capture(db, profile, capture)


@pytest.mark.asyncio
async def test_cross_environment_capture_is_not_decrypted_or_editable(db, monkeypatch):
    profile, _, _ = await canonical_profile(db)
    await service.enqueue(
        db,
        profile,
        QuidityCapture.model_validate(application()),
        source="public_fast_working_capital",
    )
    await db.commit()
    monkeypatch.setattr(quidity_client, "environment", lambda: "live")
    decrypt = AsyncMock(
        side_effect=AssertionError("A different environment must not open this snapshot")
    )
    monkeypatch.setattr(service, "decrypt", decrypt)
    view = await service.state(db, profile)
    assert view["draft"]["owners"][0]["ssn_needs_entry"]
    decrypt.assert_not_awaited()
    with pytest.raises(HTTPException, match="environment"):
        await service.enqueue(
            db, profile, QuidityCapture.model_validate(application()), source="underwriting_action"
        )


@pytest.mark.asyncio
async def test_pending_capture_completes_without_dropping_owner_and_then_dispatches_once(
    db, monkeypatch
):
    profile, _, _ = await canonical_profile(db)
    pending = QuidityCapture.model_validate(two_owners())
    row = await service.enqueue(db, profile, pending, source="underwriting_action")
    await db.commit()
    send = AsyncMock(return_value=helpers.accepted())
    monkeypatch.setattr(quidity_client, "create_application", send)
    await service.dispatch(row.id)
    send.assert_not_awaited()
    complete = two_owners()
    complete["owners"][1].update(ssn="987654321", date_of_birth="1985-02-02")
    completed = await service.enqueue(
        db, profile, QuidityCapture.model_validate(complete), source="underwriting_action"
    )
    assert completed.id == row.id and completed.status == "queued"
    await db.commit()
    await service.dispatch(row.id)
    assert send.await_count == 1
    outbound = send.await_args.args[0]
    assert (
        len(outbound["owners"]) == 2
        and sum(owner["ownership_percentage"] for owner in outbound["owners"]) == 100
    )
    assert "sole_twenty_percent_owner" not in outbound and "ssn_ref" not in json.dumps(outbound)
    assert "_canonical_baseline" not in outbound


@pytest.mark.asyncio
async def test_pending_manual_working_capture_survives_readback_but_later_canonical_edits_win(db):
    profile, _, owner = await canonical_profile(db)
    profile.current_funding_request = {"requested_amount": "40000.00"}
    capture = two_owners()
    capture["business"]["address"]["line1"] = "200 Confirmed Business Road"
    capture["loan"]["amount_requested"] = 25000
    row = await service.enqueue(
        db, profile, QuidityCapture.model_validate(capture), source="underwriting_action"
    )
    await db.commit()
    view = await service.state(db, profile)
    assert [person["ownership_percentage"] for person in view["draft"]["owners"]] == [60, 40]
    assert view["draft"]["business"]["address"]["line1"] == "200 Confirmed Business Road"
    assert view["draft"]["loan"]["amount_requested"] == 25000
    assert profile.current_funding_request["requested_amount"] == "40000.00"
    assert (
        owner.ownership_pct == 100
    )  # The working capture cannot overwrite locked canonical owner records.
    frozen = row.payload_hash
    owner.ownership_pct = 70
    profile.current_funding_request = {"requested_amount": "45000.00"}
    await db.commit()
    current = await service.state(db, profile)
    assert current["draft"]["owners"][0]["ownership_percentage"] == 70
    assert current["draft"]["loan"]["amount_requested"] == 45000
    assert (await service.latest(db, profile.id)).payload_hash == frozen
    previous_key = row.idempotency_key
    reaffirmed = await service.enqueue(
        db, profile, QuidityCapture.model_validate(capture), source="underwriting_action"
    )
    await db.commit()
    assert reaffirmed.payload_hash == frozen and reaffirmed.idempotency_key == previous_key
    view = await service.state(db, profile)
    assert view["draft"]["loan"]["amount_requested"] == 25000
    assert view["draft"]["owners"][0]["ownership_percentage"] == 60
    owner.email = None
    owner.phone = None
    owner.dob = None
    await db.commit()
    cleared = (await service.state(db, profile))["draft"]["owners"][0]
    assert not cleared["email"] and not cleared["phone"] and not cleared["date_of_birth"]
    assert not cleared["ssn_on_file"]
    owner.archived_at = datetime.now(UTC)
    await db.commit()
    assert (await service.state(db, profile))["draft"]["owners"] == []


@pytest.mark.asyncio
async def test_same_named_owner_with_conflicting_current_dob_does_not_reuse_snapshot_identity(db):
    profile, _, owner = await canonical_profile(db)
    await service.enqueue(
        db,
        profile,
        QuidityCapture.model_validate(application()),
        source="public_fast_working_capital",
    )
    await db.commit()
    assert (await service.state(db, profile))["draft"]["owners"][0]["ssn_on_file"]
    owner.dob = date(1982, 2, 2)
    await db.commit()
    view = await service.state(db, profile)
    assert view["draft"]["owners"][0]["date_of_birth"] == "1982-02-02"
    assert view["draft"]["owners"][0]["ssn_needs_entry"]
    assert not view["draft"]["owners"][0]["ssn_ref"]
    assert any(item["field"] == "owners.0.date_of_birth" for item in view["conflicts"])
