"""Confirmed vendor snapshot, protected-value allowlist and canonical comparisons."""

import copy
import hashlib
import json
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

from cryptography.exceptions import InvalidTag
from fastapi import HTTPException
from httpx import ASGITransport, AsyncClient

from app.enums import Role
from app.models.application_profile import ApplicationProfile
from app.models.quidity_submission import QuiditySubmission
from app.schemas.quidity_submission_history import SubmittedApplicationRead
from app.services import quidity_prefill
from app.services import quidity_submissions as service
from app.tests import test_quidity_submissions as helpers

database, db = helpers.database, helpers.db
ACCEPTED_AT = datetime(2026, 12, 9, 16, 12, tzinfo=UTC)
PRIVATE = "never-expose-private-snapshot-baseline"


async def accepted(db, *, payload=None):
    profile = ApplicationProfile(
        vertical="main_street", current_funding_request={"requested_amount": "273000", "revision": 1}
    )
    db.add(profile)
    await db.flush()
    body = payload or helpers.application()
    body = copy.deepcopy(body)
    body["loan"]["amount_requested"] = 250000
    body["external_reference_id"] = "qc:history:synthetic"
    body["_canonical_baseline"] = {"private": PRIVATE}
    body["owners"][0]["ssn_ref"] = PRIVATE
    body["owners"][0]["credit_collection"] = {"private": PRIVATE}
    identifier = uuid4()
    row = QuiditySubmission(
        id=identifier, profile_id=profile.id, environment="sandbox",
        external_reference_id=body["external_reference_id"], idempotency_key=str(uuid4()),
        payload_hash=hashlib.sha256(service.canonical(body)).hexdigest(),
        encrypted_payload=await service.encrypt(profile.id, identifier, body),
        consent={"source": "underwriting_action"}, status="submitted", attempts=1,
        reference_id="QDS-SYNTHETICHISTORY", submitted_at=ACCEPTED_AT, readiness={},
    )
    db.add(row)
    await db.commit()
    return profile, row, body


def canonical(body):
    value = copy.deepcopy(body)
    value.pop("_canonical_baseline", None)
    value["loan"]["amount_requested"] = 273000
    value["loan"]["purpose"] = ""
    value["business"]["phone_type"] = "mobile"
    for owner in value["owners"]:
        owner.update(ssn="", date_of_birth="", home_address={})
    return value


def use_canonical(monkeypatch, value, *, conflicts=()):
    monkeypatch.setattr(service, "draft_for_profile", AsyncMock(side_effect=lambda *args: copy.deepcopy(value)))

    async def derive(_db, _profile, draft, **kwargs):
        assert kwargs == {"canonical_only": True}
        result = quidity_prefill.Prefill(copy.deepcopy(draft))
        result.conflicts = list(conflicts)
        return result

    monkeypatch.setattr(quidity_prefill, "derive", derive)


async def test_accepted_snapshot_is_allowlisted_masked_and_immutable(db, monkeypatch):
    profile, row, body = await accepted(db)
    use_canonical(monkeypatch, canonical(body))
    encrypted_before = row.encrypted_payload
    hash_before, key_before = row.payload_hash, row.idempotency_key
    value = await service.submitted_application_read(db, profile, row)
    SubmittedApplicationRead.model_validate(value)
    assert value["available"] is True
    assert value["submitted_at"] == ACCEPTED_AT.isoformat().replace("+00:00", "Z")
    assert value["values"]["loan"]["amount_requested"] == 250000
    assert value["current_values"]["loan.amount_requested"] == 273000
    assert "loan.amount_requested" in value["different_fields"]
    assert value["values"]["business"]["tax_id_masked"] == "**-***6789"
    owner = value["values"]["owners"][0]
    assert owner["ssn_provided"] and owner["ssn_masked"] == "***-**-6789"
    assert owner["date_of_birth_provided"] and owner["home_address_provided"]
    serialized = json.dumps(value)
    for private in (PRIVATE, "123456789", "123-45-6789", "1980-01-01", "10 Private Home Lane", "_canonical_baseline", "ssn_ref", "credit_collection"):
        assert private not in serialized
    assert row.encrypted_payload == encrypted_before and row.payload_hash == hash_before
    assert row.idempotency_key == key_before and row.attempts == 1


async def test_current_amount_uses_real_canonical_request_without_vendor_limit_or_snapshot_fallback(db):
    profile, row, _body = await accepted(db)
    result = await service.submitted_application_read(db, profile, row)
    assert result["current_values"]["loan.amount_requested"] == 273000
    assert result["values"]["loan"]["amount_requested"] == 250000
    assert "loan.amount_requested" in result["different_fields"]
    assert "loan.purpose" in result["comparison_unavailable_fields"]
    assert "loan.purpose" not in result["different_fields"]
    assert "business.phone_type" not in result["compared_fields"]


async def test_current_unknown_or_conflicting_values_are_not_claimed_as_differences(db, monkeypatch):
    profile, row, body = await accepted(db)
    value = canonical(body)
    value["business"]["email"] = ""
    value["business"]["legal_name"] = "Current Name Needs Review"
    use_canonical(monkeypatch, value)
    result = await service.submitted_application_read(
        db, profile, row, conflicts=[{"field": "business.legal_name", "message": PRIVATE}]
    )
    assert "business.email" in result["comparison_unavailable_fields"]
    assert "business.legal_name" in result["review_fields"]
    assert "business.legal_name" not in result["different_fields"]
    assert "business.legal_name" not in result["current_values"]
    assert PRIVATE not in json.dumps(result)


async def test_owners_match_unique_names_instead_of_array_order_and_never_compare_protected_values(db, monkeypatch):
    payload = helpers.application()
    payload["owners"][0]["ownership_percentage"] = 60
    second = {**copy.deepcopy(payload["owners"][0]), "first_name": "Second", "last_name": "Person", "ownership_percentage": 40, "ssn": "987654321", "email": "second@example.com"}
    payload["owners"].append(second)
    profile, row, body = await accepted(db, payload=payload)
    current = canonical(body)
    current["owners"] = list(reversed(current["owners"]))
    current["owners"][0]["phone"] = "2025550199"
    use_canonical(monkeypatch, current)
    result = await service.submitted_application_read(db, profile, row)
    assert "owners" not in result["different_fields"]
    assert "owners.0.phone" not in result["different_fields"]
    assert "owners.1.phone" in result["different_fields"]
    assert result["current_values"]["owners.1.phone"] == "2025550199"
    assert "owners.0.ssn" in result["comparison_unavailable_fields"]
    assert not any(path.endswith(("ssn", "date_of_birth", "home_address")) for path in result["current_values"])


async def test_ambiguous_owner_identity_is_not_matched_to_a_different_person(db, monkeypatch):
    profile, row, body = await accepted(db)
    current = canonical(body)
    current["owners"].append(copy.deepcopy(current["owners"][0]))
    use_canonical(monkeypatch, current)
    result = await service.submitted_application_read(db, profile, row)
    assert "owners" in result["review_fields"]
    assert "owners.0.email" in result["comparison_unavailable_fields"]
    assert "owners.0.email" not in result["current_values"]


async def test_known_empty_owner_roster_is_different_and_does_not_map_private_identity(db, monkeypatch):
    profile, row, body = await accepted(db)
    value = canonical(body)
    value["owners"] = []
    use_canonical(monkeypatch, value)
    result = await service.submitted_application_read(db, profile, row)
    assert "owners" in result["different_fields"]
    assert result["current_values"]["owners"] == ""
    assert "owners.0.email" in result["comparison_unavailable_fields"]


async def test_identifiers_pasted_into_allowed_comments_remain_masked(db, monkeypatch):
    payload = helpers.application()
    payload["loan"]["comments"] = "Private identifier 123-45-6789 or 123456789 must stay masked."
    profile, row, body = await accepted(db, payload=payload)
    use_canonical(monkeypatch, canonical(body))
    result = await service.submitted_application_read(db, profile, row)
    assert "123-45-6789" not in json.dumps(result) and "123456789" not in json.dumps(result)
    assert "***-**-6789" in result["values"]["loan"]["comments"]
    assert "***-**-6789" in result["current_values"]["loan.comments"]


async def test_equivalent_phone_amount_and_name_formatting_do_not_create_false_differences(db, monkeypatch):
    profile, row, body = await accepted(db)
    value = canonical(body)
    value["loan"]["amount_requested"] = "250000.00"
    value["contact"]["first_name"] = " test "
    value["contact"]["phone"] = "+1 (202) 555-0104"
    use_canonical(monkeypatch, value)
    result = await service.submitted_application_read(db, profile, row)
    assert not {"loan.amount_requested", "contact.first_name", "contact.phone"} & set(result["different_fields"])


async def test_explicitly_cleared_ein_is_different_and_only_masked_value_is_exposed(db, monkeypatch):
    profile, row, body = await accepted(db)
    value = canonical(body)
    value["business"]["tax_id"] = ""
    value["_ein_explicitly_cleared"] = True
    use_canonical(monkeypatch, value)
    result = await service.submitted_application_read(db, profile, row)
    assert "business.tax_id" in result["different_fields"]
    assert result["current_values"]["business.tax_id"] is None


async def test_missing_or_unconfirmed_submission_has_no_history_or_fake_date(db):
    profile, row, _body = await accepted(db)
    assert await service.submitted_application_read(db, profile, None) is None
    row.status, row.reference_id = "pending_completion", None
    assert await service.submitted_application_read(db, profile, row) is None
    other_profile = SimpleNamespace(id=uuid4())
    row.status, row.reference_id = "submitted", "QDS-SYNTHETICHISTORY"
    assert await service.submitted_application_read(db, other_profile, row) is None


async def test_unavailable_snapshot_has_no_values_or_fake_confirmation(db, monkeypatch):
    profile, row, _body = await accepted(db)
    monkeypatch.setattr(service, "decrypt", AsyncMock(side_effect=InvalidTag(PRIVATE)))
    result = await service.submitted_application_read(db, profile, row)
    assert result["available"] is False and result["values"] is None
    assert result["submitted_at"] == ACCEPTED_AT.isoformat().replace("+00:00", "Z")
    assert result["different_fields"] == result["compared_fields"] == []
    assert PRIVATE not in json.dumps(result)


async def test_history_does_not_invent_a_submitted_date_for_legacy_receipt(db):
    profile, row, _body = await accepted(db)
    row.submitted_at = None
    result = await service.submitted_application_read(db, profile, row)
    assert result["available"] and result["submitted_at"] is None


async def test_history_route_keeps_role_file_and_no_store_guards(db, monkeypatch):
    from app.routers import quidity_submissions as routes
    from app.services import quidity_documents

    profile, _row, _body = await accepted(db)
    monkeypatch.setattr(quidity_documents, "state", AsyncMock(return_value={"items": []}))
    load = AsyncMock(return_value=profile)
    monkeypatch.setattr(routes.application_profiles, "load_profile", load)
    for actor in (None, SimpleNamespace(role=Role.CLIENT, id=uuid4())):
        async with AsyncClient(transport=ASGITransport(helpers.manual_app(db, actor)), base_url="http://test") as browser:
            response = await browser.get(f"/application-profiles/{profile.id}/quidity")
            assert response.status_code in {401, 403}
    load.assert_not_awaited()
    actor = SimpleNamespace(role=Role.LOAN_EXEC, id=uuid4())
    async with AsyncClient(transport=ASGITransport(helpers.manual_app(db, actor)), base_url="http://test") as browser:
        response = await browser.get(f"/application-profiles/{profile.id}/quidity")
        assert response.status_code == 200 and response.headers["cache-control"] == "no-store"
        history = response.json()["submitted_application"]
        assert history["available"] and history["values"]["loan"]["amount_requested"] == 250000
        assert history["current_values"]["loan.amount_requested"] == 273000
        load.side_effect = HTTPException(404, "Application file not found")
        denied = await browser.get(f"/application-profiles/{profile.id}/quidity")
        assert denied.status_code == 404 and "submitted_application" not in denied.json()
