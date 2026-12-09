import copy
import json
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

from app.models.application_profile import ApplicationOwner, ApplicationProfile
from app.schemas.business_ein import BusinessEinRead
from app.schemas.quidity_submission import QuidityCapture
from app.services import business_ein, quidity_client
from app.services import quidity_prefill as prefill
from app.services import quidity_submissions as service
from app.tests import test_quidity_submissions as helpers

application, public_app, public_form = helpers.application, helpers.public_app, helpers.public_form
database, db = helpers.database, helpers.db


def two_owners():
    data = application()
    data["owners"][0]["ownership_percentage"] = 60
    other = {
        **copy.deepcopy(data["owners"][0]),
        "first_name": "Second",
        "last_name": "Owner",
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
    payload["quidity_application"] = two_owners()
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
        and primary["home_address"]["line1"] == "100 Example Street"
    )
    assert (
        primary["ssn"] == ""
        and primary["ssn_on_file"]
        and primary["ssn_ref"]
        and primary["ssn_last_four"] == "6789"
    )
    assert "123456789" not in json.dumps(view["draft"]["owners"])
    assert (
        view["draft"]["business"]["tax_id"] == "123456789"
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


def test_document_identity_requires_own_business_ein_named_owner_and_independent_last_four():
    draft = application()
    draft["business"]["entity_type"] = ""
    for owner in draft["owners"]:
        owner["ssn"] = ""
    contract = source(
        {
            "merchant_legal_name": "Synthetic Test Company",
            "ein": "12-3456789",
            "guarantor_name": "Test Middle Applicant",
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
            "full_name": "Test Middle Applicant",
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
        prefill.person_key("Test", "Applicant"),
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
