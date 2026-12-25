"""Public Playbook readiness, source routes and accurate tenure regression checks."""
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
from fastapi import HTTPException

from app.routers import blueprint_reports as routes
from app.routers.public_blueprints import Save
from app.services import blueprint_sessions as sessions
from app.services.blueprint_forecast import evaluate_business_age_band
from app.services.blueprint_programs import analyze_program
from app.tests.test_blueprint_programs import TODAY, facts, program
from app.tests.test_blueprint_sessions import payload, request, result, session


@pytest.fixture(autouse=True)
def signing_secret(monkeypatch):
    monkeypatch.setattr(sessions.resource_assessments, "_secret", lambda: b"test-blueprint-secret")
    monkeypatch.setattr(sessions.blueprint_verification, "_secret", lambda: b"test-blueprint-secret")


@pytest.mark.parametrize("band,minimum,state,pending", [
    ("under_1", 1, "fail", False), ("under_1", 0.5, "fail", True),
    ("1_to_2", 1, "pass", False), ("1_to_2", 2, "fail", False),
    ("1_to_2", 1.5, "fail", True), ("2_to_4", 2, "pass", False),
    ("2_to_4", 3, "fail", True), ("5_plus", 5, "pass", False),
    ("5_plus", 7, "fail", True),
])
def test_tenure_bands_do_not_fabricate_exact_years(band, minimum, state, pending):
    rules = {"fit": {"field": "business_age_years", "op": "gte", "value": minimum}}
    evaluation, needs_date = evaluate_business_age_band(rules, {}, band)
    assert evaluation.state == state
    assert needs_date is pending


def test_unknown_band_never_silently_becomes_five_years():
    rules = {"fit": {"field": "business_age_years", "op": "gte", "value": 5}}
    assert evaluate_business_age_band(rules, {}, "unsupported")[0].state == "unknown"


@pytest.mark.parametrize("band", ["under_1", "1_to_2", "2_to_4", "5_plus"])
async def test_all_supported_bands_can_autosave_an_educational_plan_without_exact_tenure(band):
    intake, profile, link = session()
    intake.intake_state["blueprint"].update(mobile=True, answers={"business_age_band": "2_to_4"})
    saved = await sessions.save_authorized(Mock(commit=AsyncMock()), intake, profile, link,
        Save(blueprint_token="a" * 97, expected_revision=2,
             answers={"business_age_band": band, "business_age_years": 999}))
    assert saved["answers"]["business_age_band"] == band
    assert "business_age_years" not in saved["answers"]
    assert saved["lifecycle"] == "screening" and saved["revision"] == 3


def test_program_still_applies_approved_minimum_age_without_a_global_plan_gate():
    policy = program()
    policy["published_version"]["rules"] = {"fit": {"field": "business_age_years", "op": "gte", "value": 2}}
    young = analyze_program(policy, {**facts(), "public_flow_version": 3, "business_age_band": "under_1"}, today=TODAY)
    assert young["rule_state"] == "fail" and young["scenarios"] == []
    older = analyze_program(policy, {**facts(), "public_flow_version": 3, "business_age_band": "2_to_4"}, today=TODAY)
    assert older["rule_state"] == "pass" and older["scenarios"]


@pytest.mark.parametrize("version", [1, 2])
@pytest.mark.parametrize("enabled", [False, True])
async def test_new_legacy_start_never_downgrades_security(monkeypatch, version, enabled):
    monkeypatch.setattr(sessions.blueprint_verification, "configuration", lambda: {"enabled": enabled})
    db = Mock(get=AsyncMock(return_value=None), execute=AsyncMock())
    with pytest.raises(HTTPException) as error:
        await sessions.start(db, payload(answers={"public_flow_version": version}), request())
    assert error.value.status_code == 409
    db.execute.assert_not_awaited()
    db.add.assert_not_called()


async def test_legacy_start_only_replays_exact_authorized_existing_file(monkeypatch):
    intake, profile, link = session()
    data = payload(answers={"public_flow_version": 2})
    intake.intake_state["blueprint"]["start_stamp"] = sessions._stamp(data)
    authorize = AsyncMock(return_value=(intake, profile, link))
    monkeypatch.setattr(sessions, "authorize", authorize)
    db = Mock(get=AsyncMock(return_value=intake), execute=AsyncMock())
    saved = await sessions.start(db, data, request())
    assert saved["intake_id"] == str(intake.id)
    authorize.assert_awaited_once()
    db.add.assert_not_called()
    db.execute.assert_not_awaited()
    data.answers["requested_amount"] = 90000
    with pytest.raises(HTTPException) as error:
        await sessions.start(db, data, request())
    assert error.value.status_code == 409
    assert authorize.await_count == 1


async def test_configuration_outage_blocks_new_start_and_recovery_before_database(monkeypatch):
    monkeypatch.setattr(sessions.blueprint_verification, "configuration", lambda: {"enabled": False})
    db = Mock(get=AsyncMock(), execute=AsyncMock())
    for operation in (sessions.start(db, payload(answers={"public_flow_version": 3}), request()),
                      sessions.resume(db, "example@example.invalid", request())):
        with pytest.raises(HTTPException) as error:
            await operation
        assert error.value.status_code == 503
    db.get.assert_not_awaited()
    db.execute.assert_not_awaited()


async def test_contact_change_resets_possession_checks_and_keeps_file_and_consent(monkeypatch):
    intake, profile, link = session()
    intake.intake_state["legal_acceptance"] = {"email_marketing_consent": False, "sms_transactional_consent": True}
    intake.intake_state["blueprint"].update(mobile=True, answers={"business_age_band": "1_to_2"},
        verification={"sms_verified": "old", "email_verified": "old", "sms": {}, "email": {}, "recovery": {}})
    bucket = SimpleNamespace(name_sync_mode="linked")
    db = Mock(get=AsyncMock(side_effect=[None, bucket]), commit=AsyncMock())
    saved = await sessions.save_authorized(db, intake, profile, link, Save(blueprint_token="a" * 97,
        expected_revision=2, contact={"email": "changed@example.com", "phone": "+12125550124"}))
    assert not saved["verification"]["sms_verified"] and not saved["verification"]["email_verified"]
    assert intake.intake_state["blueprint"]["verification"] == {}
    assert intake.intake_state["legal_acceptance"]["email_marketing_consent"] is False
    assert saved["intake_id"] == str(intake.id) and saved["bucket_id"] == str(intake.bucket_id)


async def test_mobile_tax_pdf_uses_canonical_request_and_normal_completion_pipeline(monkeypatch):
    from app.routers import dealer_ai_intake as core

    intake, profile, link = session()
    intake.intake_state["blueprint"]["mobile"] = True
    doc = SimpleNamespace(id=uuid4())
    file = SimpleNamespace(id=uuid4(), bucket_id=intake.bucket_id, upload_link_id=link.id,
                           requested_document_id=doc.id, source_detail="Blueprint tax-return upload", status="uploaded")
    monkeypatch.setattr(routes.sessions, "authorize", AsyncMock(return_value=(intake, profile, link)))
    start = AsyncMock(return_value={"file_id": str(file.id), "upload_url": "https://example.invalid"})
    finish = AsyncMock(return_value=file)
    monkeypatch.setattr(core, "_start_upload", start)
    monkeypatch.setattr(core, "_complete_upload", finish)
    db = Mock(execute=AsyncMock(return_value=result(doc)), get=AsyncMock(return_value=file))
    body = dict(blueprint_token="a" * 97, file_name="return.pdf", size_bytes=20 * 1024 * 1024,
                idempotency_key=uuid4(), content_type="application/pdf", document_kind="tax_return")
    await routes.upload_init(routes.UploadInit(**body), request(), db)
    assert start.await_args.args[2].requested_document_id == doc.id
    assert start.await_args.kwargs["source_detail"] == "Blueprint tax-return upload"
    completed = await routes.upload_complete(routes.UploadComplete(blueprint_token="a" * 97, file_id=file.id), request(), db)
    assert completed == {"id": str(file.id), "status": "uploaded"}
    assert finish.await_args.args[2].file_id == file.id
    start.reset_mock()
    with pytest.raises(HTTPException) as error:
        await routes.upload_init(routes.UploadInit(**{**body, "document_kind": "bank_statement"}), request(), db)
    assert error.value.status_code == 422
    start.assert_not_awaited()


async def test_mobile_reports_require_sms_and_chosen_pin(monkeypatch):
    intake, profile, link = session()
    intake.intake_state["blueprint"]["mobile"] = True
    monkeypatch.setattr(routes.sessions, "authorize", AsyncMock(return_value=(intake, profile, link)))
    monkeypatch.setattr(routes.blueprint_verification, "confirmed", lambda *args: False)
    with pytest.raises(HTTPException) as error:
        await routes._owner(Mock(), "a" * 97)
    assert error.value.detail["code"] == "blueprint_sms_required"
    monkeypatch.setattr(routes.blueprint_verification, "confirmed", lambda *args: True)
    with pytest.raises(HTTPException):
        await routes._owner(Mock(), "a" * 97)


async def test_pdf_template_release_creates_new_snapshot_without_rewriting_prior_pdf(monkeypatch):
    from copy import deepcopy

    from app.models.app_settings import AppSettings
    from app.models.blueprint import BlueprintSnapshot
    from app.models.bucket import BucketFile
    from app.models.public_underwriting_intake import PublicUnderwritingIntake
    from app.services import blueprint_reports as reports

    intake, profile, _ = session()
    intake.source_kind, intake.referral_source = "public_form", "capital_blueprint"
    intake.intake_state["blueprint"].update(mobile=True, answers={"public_flow_version": 3,
        "business_age_band": "1_to_2", "tax_input_mode": "upload", "bank_input_mode": "later"})
    monkeypatch.setattr(reports, "suggested_evidence", AsyncMock(return_value={}))
    monkeypatch.setattr("app.services.blueprint_programs.build_blueprint_program_report", AsyncMock(return_value={
        "program_results": [], "missing_information": [], "status": "needs_information"}))
    stored = {}

    def execute(query):
        entity = query.column_descriptions[0].get("entity")
        if entity is PublicUnderwritingIntake:
            return SimpleNamespace(scalar_one=lambda: intake)
        if entity is AppSettings:
            return SimpleNamespace(scalar_one_or_none=lambda: None)
        if entity is BucketFile:
            return SimpleNamespace(all=lambda: [])
        assert entity is BlueprintSnapshot
        mark = next(value for key, value in query.compile().params.items() if "input_fingerprint" in key)
        return SimpleNamespace(scalar_one_or_none=lambda: stored.get(mark))

    def add(row):
        row.id = uuid4()
        stored[row.input_fingerprint] = row

    def prior_snapshot(query):
        params = query.compile().params.values()
        assert intake.id in params and "waiting_evidence" in params
        return next((row.id for row in stored.values()
                     if row.id not in params and row.pdf_status != "waiting_evidence"), None)

    db = Mock(execute=AsyncMock(side_effect=execute), add=Mock(side_effect=add), flush=AsyncMock(),
              scalar=AsyncMock(side_effect=prior_snapshot))
    queue = AsyncMock(return_value=uuid4())
    monkeypatch.setattr(reports.working_capital_alerts, "queue_playbook", queue)
    monkeypatch.setattr(reports, "PDF_TEMPLATE_VERSION", 2)
    waiting, receipt = await reports.snapshot_for(db, intake, profile)
    assert waiting.pdf_status == "waiting_evidence" and receipt is None
    queue.assert_not_awaited()
    intake.intake_state["blueprint"]["answers"]["tax_input_mode"] = "later"
    previous, receipt = await reports.snapshot_for(db, intake, profile)
    assert previous.pdf_status == "queued" and receipt == queue.return_value
    queue.assert_awaited_once_with(db, intake.id, completed=True)
    previous.pdf_status, previous.pdf_file_id = "ready", uuid4()
    previous_payload = deepcopy(previous.report)
    old_file = previous.pdf_file_id
    assert await reports.snapshot_for(db, intake, profile) == (previous, None)
    monkeypatch.setattr(reports, "PDF_TEMPLATE_VERSION", 3)
    updated, receipt = await reports.snapshot_for(db, intake, profile)
    assert receipt is None
    queue.assert_awaited_once()
    assert updated.id != previous.id and updated.input_fingerprint != previous.input_fingerprint
    assert updated.report["pdf_template_version"] == 3 and updated.pdf_status == "queued"
    assert previous.report == previous_payload and previous.pdf_file_id == old_file and previous.pdf_status == "ready"
    assert len(stored) == 3
