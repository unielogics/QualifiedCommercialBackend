"""Staged UltraFlex completion with synthetic evidence and no provider traffic."""

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import func, select

from app.models.activity import Activity
from app.models.bucket import BucketFile, BucketRequestedDocument
from app.models.middesk_prefill_cache import MiddeskPrefillSnapshot
from app.models.public_underwriting_intake import PublicUnderwritingIntake
from app.models.ultraflex_draft import UltraFlexDraft
from app.routers import ultraflex_application as routes
from app.services.file_overview import campaign_overview, reporting_period
from app.services.pilot_campaign_attribution import intake_acquisition
from app.services.ultraflex_clock import decision_deadline, remaining_business_seconds
from app.services.ultraflex_offer import read_report, record_visit
from app.services.ultraflex_offer_labels import visit_key
from app.services.ultraflex_progress import PROGRESS_KEY, STEPS, staff_progress
from app.tests.test_quidity_submissions import public_application
from app.tests.test_ultraflex_sessions import (
    CONTACT,
    PIN,
    URL,
    browser,
    database,  # noqa: F401 - pytest fixture
    staged_app,  # noqa: F401 - pytest fixture
    start,
    verify,
)


def test_two_hour_eastern_deadline_counts_only_open_time():
    eastern = ZoneInfo("America/New_York")
    friday = datetime(2026, 3, 6, 17, 30, tzinfo=eastern)
    deadline = decision_deadline(friday)
    assert deadline == datetime(2026, 3, 9, 14, 30, tzinfo=UTC)
    assert remaining_business_seconds(friday, deadline) == 7200
    assert remaining_business_seconds(datetime(2026, 3, 7, 12, tzinfo=eastern), deadline) == 5400
    assert remaining_business_seconds(deadline, deadline) == 0
    assert decision_deadline(datetime(2026, 12, 14, 8, 59, tzinfo=eastern)).astimezone(eastern).hour == 11


async def _set_uploads(db, intake, owner_id, statements=3):
    statement = BucketRequestedDocument(bucket_id=intake.bucket_id, name="Bank statements",
        category="bank_statement", requirement_key=routes.STATEMENT, allow_multiple_files=True)
    license_slot = BucketRequestedDocument(bucket_id=intake.bucket_id, name="Front of driver's license",
        category="identity", requirement_key=routes.OWNER_LICENSE + owner_id)
    db.add_all([statement, license_slot])
    await db.flush()
    for index in range(statements + 1):
        is_statement = index < statements
        identifier = uuid4()
        db.add(BucketFile(
            id=identifier, bucket_id=intake.bucket_id, source_kind="public_form", source_detail=routes.SOURCE,
            requested_document_id=statement.id if is_statement else license_slot.id,
            file_name=f"fixture-{index}.pdf", s3_key=f"synthetic/{identifier}.pdf",
            content_type="application/pdf", content_hash=f"{index + 1:064x}", size_bytes=128, status="uploaded",
        ))
    await db.commit()


@pytest.mark.parametrize("source_locked", [False, True])
@pytest.mark.parametrize("labels", [
    pytest.param(None, id="guide-search"),
    {},
    {"utm_source": "meta", "utm_medium": "paid_social", "utm_campaign": "ultraflex_retarget", "utm_content": "video_a"},
    {"utm_source": "google", "utm_medium": "cpc", "utm_campaign": "ultraflex_pmax", "utm_content": "asset_en"},
    {"utm_source": "facebook", "utm_medium": "paid_social", "utm_campaign": "ultraflex_retarget", "utm_content": "image_b"},
    {"utm_source": "google", "utm_medium": "cpc", "utm_campaign": "ultraflex_search", "utm_content": "core_en"},
    pytest.param({"utm_source": "google", "utm_medium": "cpc", "utm_campaign": "ultraflex_search",
                  "utm_content": "core_en", "campaign_id": "987", "ad_group_id": "741",
                  "ad_id": "551234567890123456"}, id="search-with-ad-id"),
])
async def test_staged_submission_waits_for_bank_and_uploads_then_records_one_case(
    staged_app, monkeypatch, source_locked, labels,  # noqa: F811
):
    app, db, _, deliveries = staged_app
    app.include_router(routes.router, prefix="/api/v1/public/small-business-loans")
    monkeypatch.setattr(routes, "get_settings", lambda: SimpleNamespace(
        ultraflex_staged_enabled=True, quidity_public_enabled=True,
        ultraflex_decision_sla_enabled=True, ultraflex_soft_pull_confirmed=False,
    ))
    monkeypatch.setattr(routes.quidity_client, "environment", lambda: "sandbox")
    monkeypatch.setattr(routes.quidity_client, "configured", lambda: True)
    monkeypatch.setattr(routes.business_ein, "record_application", AsyncMock())
    monkeypatch.setattr(routes, "_check_bank", AsyncMock(return_value=(
        "prequalified", {"assessment": {"selected_account_key": "verified"}, "policy": {"bank": {"required_periods": 3}}},
    )))
    monkeypatch.setattr(routes, "_eligible_delivery_files", AsyncMock(return_value=[{"file_id": "verified-source"}]))
    enqueue = AsyncMock(return_value=SimpleNamespace(status="queued", reference_id=None))
    monkeypatch.setattr(routes.quidity_submissions, "enqueue", enqueue)
    monkeypatch.setattr(routes.quidity_submissions, "latest", AsyncMock(return_value=None))

    async with browser(app) as client:
        assert (await client.get(f"{URL}/status")).status_code == 401
        guide_search = labels is None
        sent = dict(labels or {})
        offer = sent.get("utm_source") == "facebook"
        if offer:
            nonce = str(uuid4())
            key = visit_key(nonce)
            await record_visit(db, key, "en", labels)
            await db.commit()
            sent["offer_visit_id"] = nonce
        contact = {key: value for key, value in CONTACT.items() if not guide_search or key != "full_name"}
        first = await client.post(f"{URL}/start", json={"contact": contact, "privacy_acknowledged": True,
            "verification_flow": "sms_first", "locale": "en",
            **({"guide_search_handoff": True, "application_flow": "banking_first"} if guide_search else {"campaign_attribution": sent}),
            "guide_source": "loan_basics", "source_path": "/ultraflex"})
        assert first.status_code == 200, first.text
        assert await db.scalar(select(func.count()).select_from(PublicUnderwritingIntake)) == 1
        if sent.get("ad_id"):
            retry = await client.post(f"{URL}/start", json={
                "contact": contact, "privacy_acknowledged": True, "verification_flow": "sms_first",
                "campaign_attribution": {**sent, "ad_id": "99999"},
            })
            assert retry.status_code == 200, retry.text
            assert sent["ad_id"] not in retry.text + first.text
        if guide_search:
            confirmed = await client.patch(URL, json={
                "revision": first.json()["revision"], "business_confirmed": True,
                "business": {"legal_name": "Synthetic Company", "entity_type": "llc",
                    "address": {"line1": "1 Test Street", "city": "Orlando", "state": "FL", "zip": "32801"}},
            })
            assert confirmed.status_code == 200, confirmed.text
        assert (await client.get(f"{URL}/status")).status_code == 403
        await verify(client, deliveries, "sms", code_length=4)
        pin = await client.post(f"{URL}/pin", json={"pin": PIN})
        assert pin.status_code == 200, pin.text
        assert pin.json()["banking_ready"]
        assert pin.json()["verification"]["email_verified"] is False
        data = public_application()
        data["loan"]["amount_requested"] = 75000
        revision = pin.json()["revision"]
        if guide_search:
            monkeypatch.setattr(routes, "_plaid_stage", AsyncMock(return_value="ready"))
            screen = await client.post(f"{URL}/bank-screen", json={"operating_account_key": None})
            assert screen.status_code == 200 and screen.json()["can_continue"]
            applicant = await client.patch(URL, json={"revision": revision, "applicant": {
                "first_name": "Avery", "last_name": "Reed", "confirm_contact": True, "role": "owner",
            }})
            assert applicant.status_code == 200, applicant.text
            revision = applicant.json()["revision"]
        state = await client.patch(URL, json={"revision": revision, "owners": [{
            "first_name": data["owners"][0]["first_name"], "last_name": data["owners"][0]["last_name"],
            "email": data["owners"][0]["email"], "phone": data["owners"][0]["phone"], "ownership_percentage": 100,
        }]})
        assert state.status_code == 200, state.text
        owner_id = state.json()["owners"][0]["id"]
        final = {"revision": state.json()["revision"], "application": data, "owner_ids": [owner_id],
            "quidity_environment": "sandbox", "credit_consent": True, "quidity_consent": True}
        pending_email = await client.post(f"{URL}/submit", json=final)
        assert pending_email.status_code == 403, pending_email.text
        assert pending_email.json()["detail"]["code"] == "ultraflex_final_email_required"
        enhanced = await client.post(f"{URL}/enhanced", json={
            "program_key": "small_business_ez_term", "email_resume": True,
        })
        assert enhanced.status_code == 403, enhanced.text
        assert enhanced.json()["detail"]["code"] == "ultraflex_final_email_required"
        enqueue.assert_not_awaited()
        verified_email = await verify(client, deliveries, "email")
        final["revision"] = verified_email["revision"]
        with monkeypatch.context() as saved:
            saved.setattr(routes, "read_tax_id", AsyncMock(return_value="987654324"))
            mismatch = await client.post(f"{URL}/submit", json=final)
            assert mismatch.status_code == 409 and "saved EIN" in mismatch.text
            assert "987654324" not in mismatch.text
        rejected = await client.post(f"{URL}/submit", json=final)
        assert rejected.status_code == 422 and "license" in rejected.text
        enqueue.assert_not_awaited()
        intake = await db.scalar(select(PublicUnderwritingIntake))
        await _set_uploads(db, intake, owner_id)
        if source_locked:
            snapshot = MiddeskPrefillSnapshot(
                id=uuid4(), ein_fingerprint="f" * 64, fetched_at=datetime.now(UTC), encrypted_body=b"synthetic",
                suggestions={"legal_name": "Synthetic  Exact, L.L.C.", "entity_type": "llc"},
            )
            draft = await db.scalar(select(UltraFlexDraft))
            draft.middesk_prefill = snapshot
            draft.business = {"confirmed": True}
            await db.commit()
            monkeypatch.setattr(routes, "read_tax_id", AsyncMock(return_value=data["business"]["tax_id"].replace("-", "")))
            stale_name = await client.post(f"{URL}/submit", json=final)
            assert stale_name.status_code == 409
            assert stale_name.json()["detail"]["code"] == "ultraflex_prefill_business_changed"
            enqueue.assert_not_awaited()
            final["application"]["business"].update(
                legal_name="Synthetic  Exact, L.L.C.", entity_type="llc", start_month=7, start_year=1999,
            )
        with monkeypatch.context() as bank:
            bank.setattr(routes, "_check_bank", AsyncMock(return_value=("not_matched", {})))
            returned = await client.post(f"{URL}/submit", json=final)
            assert returned.status_code == 200 and returned.json()["bank_outcome"] == "not_matched"
            assert "google_submission_nonce" not in returned.json()
            enqueue.assert_not_awaited()
        submitted = await client.post(f"{URL}/submit", json=final)
        assert submitted.status_code == 200, submitted.text
        assert submitted.json()["bank_outcome"] == "prequalified"
        assert submitted.json()["review"]["target_at"]
        one_time = submitted.json()["google_submission_nonce"]
        assert UUID(one_time).version == 4 and "no-store" in submitted.headers["cache-control"]
        replay = await client.post(f"{URL}/submit", json=final)
        assert replay.status_code == 200 and "google_submission_nonce" not in replay.json()
        assert one_time not in str(intake.intake_state) + str(enqueue.call_args)
        assert await db.scalar(select(func.count()).select_from(PublicUnderwritingIntake)) == 1
        enqueue.assert_awaited_once()
        await db.refresh(intake)
        assert intake.intake_state[PROGRESS_KEY]["saved_steps"] == list(STEPS)
        progress = (await staff_progress(db, [intake]))[intake.id]
        assert progress["completion_pct"] == 100 and progress["progress_stage"] == "submitted"
        assert progress.get("guide_source") == (None if labels else "loan_basics")
        for private in ("guide_source", "loan_basics", "guide_search_handoff", "ultraflex_search",
                        "saved_steps", "completed_steps", "completion_pct"):
            assert private not in submitted.text + str(enqueue.call_args.args[2].model_dump()) + str(enqueue.call_args.kwargs)
        expected = {"page": "/ultraflex", **(labels or {})}
        if sent.get("ad_id"):
            expected["ad_metadata"] = {k: expected.pop(k) for k in ("campaign_id", "ad_group_id", "ad_id")}
            assert intake_acquisition(intake)["ad_id"] == sent["ad_id"]
            for private in ("ad_metadata", sent["ad_id"]):
                assert private not in submitted.text + str(enqueue.call_args.args[2].model_dump()) + str(enqueue.call_args.kwargs)
        if guide_search:
            expected.update(utm_source="google", utm_medium="cpc", utm_campaign="ultraflex_search", utm_content="core_en")
        if guide_search or sent.get("ad_id"):
            meta, pmax, search = await campaign_overview(db, [intake, intake], {})
            assert not meta and not pmax
            row, = search
            assert (row.tagged_files, row.application_starts, row.application_submissions, row.funding_confirmations) == (1, 1, 1, 0)
        if offer:
            expected.update(utm_source="meta", offer_source="facebook", offer_visit_ref=key.hex)
            day = (await db.get(Activity, key)).occurred_at.date()
            row, = (await read_report(db, reporting_period(day, day, "UTC"), {})).rows
            assert row.source == "facebook" and row.content == "image_b"
            assert (row.landing_visits, row.application_starts, row.application_submissions, row.funding_confirmations) == (1, 1, 1, 0)
            capture = enqueue.call_args.args[2].model_dump()
            for private in (nonce, key.hex, "offer_source", "offer_visit_ref", "utm_campaign"):
                assert private not in str(capture) + str(enqueue.call_args.kwargs) + submitted.text
        assert intake.intake_state["signup_attribution"] == expected
        assert "utm_campaign" not in submitted.text
        assert "utm_campaign" not in str(enqueue.call_args.kwargs)
        assert enqueue.call_args.kwargs["initial_file_ids"] == ["verified-source"]
        if source_locked:
            business = enqueue.call_args.args[2].business
            assert business.legal_name == "Synthetic  Exact, L.L.C."
            assert business.start_month is None and business.start_year is None


async def test_representative_resumes_same_file_without_submitting_as_owner(staged_app, monkeypatch):  # noqa: F811
    app, db, _, deliveries = staged_app
    app.include_router(routes.router, prefix="/api/v1/public/small-business-loans")
    latest = AsyncMock()
    monkeypatch.setattr(routes.quidity_submissions, "latest", latest)

    async with browser(app) as client, browser(app) as resumed_client:
        started = await client.post(f"{URL}/start", json={
            "contact": CONTACT, "privacy_acknowledged": True, "applicant_role": "representative",
        })
        assert started.status_code == 200, started.text
        assert started.json()["applicant_role"] == "representative"
        assert (await start(client)).json()["applicant_role"] == "representative"
        intake = await db.scalar(select(PublicUnderwritingIntake))
        assert intake.intake_state["ultraflex_draft_progress"]["applicant_role"] == "representative"

        issued = await resumed_client.post(f"{URL}/resume", json={"email": CONTACT["email"]})
        resumed = await resumed_client.post(f"{URL}/resume/confirm", json={
            "challenge": issued.json()["challenge"], "code": deliveries.call_args.args[-1],
        })
        assert resumed.status_code == 200, resumed.text
        assert resumed.json()["applicant_role"] == "representative"
        await verify(resumed_client, deliveries, "sms")
        pin = await resumed_client.post(f"{URL}/pin", json={"pin": PIN})
        assert pin.status_code == 200, pin.text

        data = public_application()
        rejected = await resumed_client.post(f"{URL}/submit", json={
            "revision": pin.json()["revision"], "application": data, "owner_ids": [str(uuid4())],
            "quidity_environment": "sandbox", "credit_consent": True, "quidity_consent": True,
        })
        assert rejected.status_code == 409, rejected.text
        assert rejected.json()["detail"]["code"] == "ultraflex_owner_submission_required"
        latest.assert_not_awaited()
        assert await db.scalar(select(func.count()).select_from(PublicUnderwritingIntake)) == 1
