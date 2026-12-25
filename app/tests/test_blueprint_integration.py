"""Real cached-analysis shapes and private artifact integration boundaries."""
import hashlib
from datetime import UTC, datetime
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
from fastapi import BackgroundTasks, HTTPException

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
    receipt = uuid4()
    monkeypatch.setattr(reports, "snapshot_for", AsyncMock(return_value=(Mock(), receipt)))
    monkeypatch.setattr(reports, "snapshot_read", lambda value: {"report": {}})
    background = BackgroundTasks()
    response = await routes.room_report(Mock(), Mock(), background, Mock(commit=AsyncMock()))
    task, = background.tasks
    assert task.func is reports.working_capital_alerts.deliver_receipt and task.args == (receipt,)
    assert str(receipt) not in str(response)
    assert response["progress"]["revision"] == 3
    assert "nonce" not in str(response) and "start_stamp" not in str(response)


async def test_public_report_dispatches_only_after_commit_and_only_for_new_receipts(monkeypatch):
    intake = SimpleNamespace(intake_state={})
    monkeypatch.setattr(routes, "_owner", AsyncMock(return_value=(intake, Mock(), Mock())))
    receipt = uuid4()
    snapshot = AsyncMock(side_effect=[(Mock(), receipt), (Mock(), None), (Mock(), uuid4())])
    monkeypatch.setattr(reports, "snapshot_for", snapshot)
    monkeypatch.setattr(reports, "snapshot_read", lambda value: {"report": {}})
    db = Mock(commit=AsyncMock(side_effect=[None, None, RuntimeError("rollback")]))
    background = BackgroundTasks()
    assert await routes.report(Mock(), background, db) == {"report": {}}
    task, = background.tasks
    assert task.func is reports.working_capital_alerts.deliver_receipt and task.args == (receipt,)
    await routes.report(Mock(), background, db)
    with pytest.raises(RuntimeError, match="rollback"):
        await routes.report(Mock(), background, db)
    assert len(background.tasks) == 1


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
    intake = SimpleNamespace(id=uuid4(), bucket_id=uuid4(), full_name="Owner", email="owner@example.com", intake_state={})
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


async def test_typed_bank_upload_before_pin_uses_the_right_request_and_hides_file_details(monkeypatch):
    from app.routers import dealer_ai_intake

    intake = SimpleNamespace(bucket_id=uuid4(), full_name="Owner", email="owner@example.com")
    link = SimpleNamespace(id=uuid4(), passcode_set_by_client_at=None)
    document = SimpleNamespace(id=uuid4())
    monkeypatch.setattr(routes.sessions, "authorize", AsyncMock(return_value=(intake, Mock(), link)))
    uploaded = SimpleNamespace(id=uuid4(), status="uploaded", bucket_id=intake.bucket_id,
        upload_link_id=link.id, requested_document_id=document.id, source_detail="Blueprint bank-statement upload")
    initiate = AsyncMock(return_value={"file_id": uploaded.id, "upload_url": "https://example.invalid"})
    monkeypatch.setattr(dealer_ai_intake, "_start_upload", initiate)
    monkeypatch.setattr(dealer_ai_intake, "_complete_upload", AsyncMock(return_value=uploaded))
    db = Mock(get=AsyncMock(return_value=uploaded), execute=AsyncMock(return_value=results(value=document)))
    fields = dict(blueprint_token="x" * 97, file_name="statement.pdf", size_bytes=100, idempotency_key=uuid4())
    with pytest.raises(HTTPException) as bad_media:
        await routes.upload_init(routes.UploadInit(**fields, document_kind="bank_statement", content_type="image/png"), Mock(), db)
    assert bad_media.value.status_code == 422
    await routes.upload_init(routes.UploadInit(**fields, document_kind="bank_statement"), Mock(), db)
    assert initiate.await_args.args[2].requested_document_id == document.id
    complete = routes.UploadComplete(blueprint_token=fields["blueprint_token"], file_id=uploaded.id)
    assert await routes.upload_complete(complete, Mock(), db) == {"id": str(uploaded.id), "status": "uploaded"}
    uploaded.upload_link_id = uuid4()
    with pytest.raises(HTTPException) as different_link:
        await routes.upload_complete(complete, Mock(), db)
    assert different_link.value.status_code == 404
    with pytest.raises(HTTPException):
        await routes.evidence(routes.Access(blueprint_token=fields["blueprint_token"]), db)


def test_playbook_interactive_report_does_not_contain_program_results():
    row = SimpleNamespace(id=uuid4(), locale="en", pdf_status="ready", pdf_file_id=None, report={
        "facts": {"requested_amount": 100000}, "summary": "Example Term can support $80,000",
        "current": {"scenarios": []}, "goal_comparison": {"minimum": 80000}, "prospective": {},
        "program_results": [{"program_name": "Example Term"}], "missing_information": ["Example Term rule"],
        "accountant_worksheet": {"sections": [], "next_return_targets": [{"program_name": "Example Term"}], "planning_note": "Example Term is pending"},
    })
    interactive = reports.snapshot_read(row)["report"]
    assert "Example Term" not in str(interactive)
    assert interactive["facts"]["requested_amount"] == 100000
    assert row.report["program_results"] and row.report["accountant_worksheet"]["next_return_targets"]


async def test_denied_pdf_email_still_saves_the_private_pdf(monkeypatch):
    from app.services import payment_authorization as storage

    intake = SimpleNamespace(id=uuid4(), bucket_id=uuid4(), full_name="Owner", email="owner@example.com",
        intake_state={"legal_acceptance": {"blueprint_delivery_requested": False}})
    row = SimpleNamespace(id=uuid4(), intake_id=intake.id, report={}, contact={}, locale="en",
        created_at=datetime.now(UTC), input_fingerprint="pdf-fingerprint")
    existing_file = SimpleNamespace(id=uuid4())
    monkeypatch.setattr(reports, "get_settings", lambda: SimpleNamespace(buckets_s3_prefix="private"))
    monkeypatch.setattr(reports, "render_blueprint_pdf", lambda *args: b"pdf")
    monkeypatch.setattr(storage, "put_private_s3_object", lambda **kwargs: {"created": True})
    db = Mock(get=AsyncMock(return_value=intake), execute=AsyncMock(return_value=results(value=existing_file)))
    await reports._make_pdf(db, row)
    assert row.pdf_status == "ready" and row.pdf_file_id == existing_file.id
    assert db.execute.await_count == 1
    db.add.assert_not_called()
