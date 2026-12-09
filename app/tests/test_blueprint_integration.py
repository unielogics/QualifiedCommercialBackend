"""Real cached-analysis shapes and private artifact integration boundaries."""
import hashlib
from datetime import UTC, datetime
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
from fastapi import HTTPException

from app.models.bucket import BucketFile
from app.routers import blueprint_reports as routes
from app.services import blueprint_reports as reports


def results(rows=None, value=None):
    return SimpleNamespace(all=lambda: rows or [], scalar_one_or_none=lambda: value)


def source(facts, content_hash="same", analysis_hash="same"):
    file = SimpleNamespace(id=uuid4(), file_name="business-return.pdf", content_hash=content_hash)
    analysis = SimpleNamespace(status="completed", classification="tax_return", content_hash=analysis_hash,
                               analysis={"key_facts": facts, "fact_citations": {"gross_receipts": [{"page": 1, "line_label": "Gross receipts"}]}})
    return file, analysis


async def test_real_key_facts_shape_produces_source_bound_suggestions():
    file, analysis = source({"gross_receipts": 250000, "ordinary_business_income": 32000,
                             "tax_year": 2025, "tax_form": "1120s", "depreciation": 5000})
    db = Mock(execute=AsyncMock(return_value=results([(file, analysis)])))
    data = await reports.suggested_evidence(db, SimpleNamespace(bucket_id=uuid4(), intake_state={}))
    assert data["suggested_answers"] == {"annual_revenue": 250000, "tax_income": 32000,
        "tax_year": 2025, "tax_form": "1120s", "depreciation": 5000}
    assert data["sources"]["annual_revenue"]["page"] == 1
    assert data["sources"]["tax_income"]["requires_confirmation"]
    assert data["selected_source_file_id"] == str(file.id)


async def test_missing_fields_are_never_filled_from_a_different_return():
    current = source({"gross_receipts": 250000, "tax_year": 2025, "tax_form": "1120S"})
    older = source({"ordinary_business_income": 90000, "tax_year": 2024, "depreciation": 70000, "tax_form": "1120S"})
    db = Mock(execute=AsyncMock(return_value=results([current, older])))
    data = await reports.suggested_evidence(db, SimpleNamespace(bucket_id=uuid4(), intake_state={}))
    assert data["suggested_answers"]["tax_year"] == 2025
    assert "tax_income" not in data["suggested_answers"] and "depreciation" not in data["suggested_answers"]
    assert data["selection_required"] is False
    assert data["tax_evidence"]["status"] == "ready"


async def test_superseded_file_analysis_cannot_supply_new_snapshot_numbers():
    file, analysis = source({"gross_receipts": 250000}, content_hash="replacement", analysis_hash="superseded")
    db = Mock(execute=AsyncMock(return_value=results([(file, analysis)])))
    data = await reports.suggested_evidence(db, SimpleNamespace(bucket_id=uuid4(), intake_state={}))
    assert data["suggested_answers"] == {}


async def test_room_report_does_not_disclose_session_nonce_or_request_fingerprint(monkeypatch):
    intake = SimpleNamespace(intake_state={"blueprint": {"revision": 3, "answers": {}, "token_nonce": "internal",
        "resume_token_nonce": "also-internal", "start_stamp": "internal-fingerprint", "current_step": 4}})
    monkeypatch.setattr(routes, "_room", AsyncMock(return_value=(intake, Mock(), Mock())))
    monkeypatch.setattr(reports, "snapshot_for", AsyncMock(return_value=Mock()))
    monkeypatch.setattr(reports, "snapshot_read", lambda value: {"report": {}})
    response = await routes.room_report(Mock(), Mock(), Mock(commit=AsyncMock()))
    assert response["progress"]["revision"] == 3
    assert "nonce" not in str(response) and "start_stamp" not in str(response)


async def test_room_report_cannot_skip_initial_pin_choice(monkeypatch):
    from app.routers import application_profiles
    identifier, bucket_id, link_id = uuid4(), uuid4(), uuid4()
    link = SimpleNamespace(id=link_id, bucket_id=bucket_id, passcode_set_by_client_at=None)
    profile = SimpleNamespace(intake_id=identifier)
    intake = SimpleNamespace(bucket_id=bucket_id, bucket_upload_link_id=link_id, intake_state={"experience_mode": "blueprint"})
    monkeypatch.setattr(application_profiles, "_public_application_room", AsyncMock(return_value=(link, profile)))
    with pytest.raises(HTTPException):
        await routes._room(Mock(get=AsyncMock(return_value=intake)), Mock(room_token="room", passcode="123456"), Mock())


async def test_pdf_replay_metadata_describes_stored_bytes(monkeypatch):
    from app.services import payment_authorization as storage
    intake = SimpleNamespace(id=uuid4(), bucket_id=uuid4(), full_name="Owner", email="owner@example.com")
    row = SimpleNamespace(id=uuid4(), intake_id=uuid4(), report={}, contact={}, locale="en",
                          created_at=datetime.now(UTC), input_fingerprint="fingerprint")
    settings = SimpleNamespace(buckets_s3_prefix="private", s3_bucket="bucket")
    monkeypatch.setattr(reports, "get_settings", lambda: settings)
    monkeypatch.setattr(reports, "render_blueprint_pdf", lambda *args: b"fresh-rendered-pdf")
    monkeypatch.setattr(storage, "put_private_s3_object", lambda **kwargs: {"created": False, "version_id": "original-version"})
    client = Mock(get_object=Mock(return_value={"Body": BytesIO(b"original-stored-pdf")}))
    monkeypatch.setattr(storage, "_private_s3_client", lambda: client)
    db = Mock(get=AsyncMock(return_value=intake), execute=AsyncMock(side_effect=[results(), results(value=uuid4())]), flush=AsyncMock())
    await reports._make_pdf(db, row)
    file = next(call.args[0] for call in db.add.call_args_list if isinstance(call.args[0], BucketFile))
    assert file.content_hash == hashlib.sha256(b"original-stored-pdf").hexdigest()
    assert file.size_bytes == len(b"original-stored-pdf")
    assert file.s3_version_id == "original-version"


@pytest.mark.parametrize("amount", [0, 4000])
def test_known_scalar_debt_is_not_repeated_as_a_missing_task(amount):
    report = reports.report_copy({"current_monthly_debt_payments": amount}, {"status": "needs_information"}, None, "en")
    assert "debt" not in {action["key"] for action in report["actions"]}
