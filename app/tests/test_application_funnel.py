"""Actual reporting route and temporary ORM records only. No providers."""
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from sqlalchemy.dialects import postgresql

from app.enums import Role
from app.models.application_profile import ApplicationPlaidItem
from app.models.bucket import BucketFile, BucketRequestedDocument
from app.models.ez_term_draft import EzTermDraft
from app.models.payments import ActualFundingConfirmation
from app.models.ultraflex_draft import UltraFlexDraft
from app.services import application_funnel as service
from app.tests.test_file_overview import add_file
from app.tests.test_ultraflex_offer import (
    DAY,
    META,
    PERIOD,
    SEARCH,
    STAMP,
    database,  # noqa: F401
    setup_offer,  # noqa: F401
    staged_app,  # noqa: F401
)
from app.tests.test_ultraflex_sessions import URL, browser, verify

PATH = "/api/v1/admin/ai-underwriter-leads/application-funnel"
DATES = {"date_from": str(DAY), "date_to": str(DAY)}
SIGNUP = {**SEARCH, "ad_metadata": {"campaign_id": "51", "ad_id": "9134567890123456789"}}


def at(minutes):
    return STAMP + timedelta(minutes=minutes)


async def draft(db, *, tags=SIGNUP, source="public_form", submitted=False, history=False):
    slots = [str(uuid4()), str(uuid4())]
    case = {"bank_outcome": "review_needed", "evidence": {"checked_at": at(11).isoformat()}}
    if submitted:
        case.update(submitted_at=at(20).isoformat(), manual_review=True)
    steps = ["verification", "business", "banking", "owners"]
    state = {
        "experience_mode": "ultraflex_staged", "signup_attribution": tags,
        "ultraflex_application": case, "ultraflex_draft_progress": {} if history else {"saved_steps": steps},
    }
    row, bucket, profile = await add_file(db, source_kind=source, profile_status="screening", intake_state=state)
    item = UltraFlexDraft(
        email="synthetic@example.test", phone="2025550101", locale="es", session_hash=uuid4().hex,
        session_expires_at=at(60), expires_at=at(60), created_at=STAMP,
        intake_id=row.id, bucket_id=bucket.id, profile_id=profile.id, verification={"flow": "sms_first"},
        sms_verified_at=at(1), pin_configured_at=at(2), owners=[{"id": key} for key in slots],
        submitted_at=at(20) if submitted else None,
    )
    db.add(item)
    return item, profile, row


async def upload(db, item, requirement, content, **values):
    slot = BucketRequestedDocument(bucket_id=item.bucket_id, name="Synthetic", requirement_key=requirement)
    db.add(slot)
    await db.flush()
    db.add(BucketFile(
        bucket_id=item.bucket_id, requested_document_id=slot.id, source_detail="UltraFlex staged application",
        content_type="application/pdf", s3_key="private", content_hash=content, file_name="private.pdf", **values
    ))


async def test_stages_are_file_scoped_and_do_not_multiply_receipts(setup_offer, monkeypatch):  # noqa: F811
    app, db, deliveries, _, actor = setup_offer
    monkeypatch.setattr(service.plaid_client, "environment", lambda: "sandbox")
    for n in range(15):
        item, profile, intake = await draft(db, submitted=n < 5)
        if n < 10:
            for status, env in (("active", "sandbox"), ("active", "sandbox")):
                db.add(ApplicationPlaidItem(profile_id=profile.id, item_id=uuid4().hex,
                    status=status, environment=env, created_at=at(5)))
            docs = ("a", "b", "c") if n < 5 else ("a", "a", "b")
            for digest in docs:
                await upload(db, item, "ultraflex_staged_bank_statement", digest)
            await upload(db, item, "ultraflex_staged_bank_statement", "d", deleted_at=at(20))
            await upload(db, item, "ultraflex_staged_bank_statement", "e", document_version_status="superseded")
            for owner in item.owners:
                await upload(db, item, service.OWNER_LICENSE + owner["id"], uuid4().hex)
            if n >= 5:
                item.owners = [item.owners[0], {"id": str(uuid4())}]
        else:
            for status, env in (("revoked", "sandbox"), ("active", "production")):
                db.add(ApplicationPlaidItem(profile_id=profile.id, item_id=uuid4().hex, status=status, environment=env))
        if n < 5:
            profile.underwriting_updated_at = at(30)
            profile.underwriting_updated_by_user_id = uuid4()
            db.add(ActualFundingConfirmation(application_profile_id=profile.id, actual_funding_date=DAY,
                actual_funded_amount=50000, funding_party_name="Synthetic", version=1, confirmed_at=at(60)))
        elif n < 10:
            profile.underwriting_updated_at = at(30)
            db.add(ActualFundingConfirmation(application_profile_id=profile.id, actual_funding_date=DAY,
                actual_funded_amount=50000, funding_party_name="Synthetic", version=1,
                confirmed_at=at(60), superseded_at=at(70)))
    # A different path, a detached profile and an out-of-period draft must not join.
    await add_file(db, intake_state={"source": "small_business_loans", "small_business_request_hash": "legacy"})
    _, _, other = await draft(db)
    other.created_at = at(1500)
    _, mismatch, _ = await draft(db)
    mismatch.intake_id = uuid4()
    await db.commit()
    actor.role = Role.LOAN_EXEC
    async with browser(app) as client:
        response = await client.get(PATH, params=DATES)
        assert response.status_code == 200 and "no-store" in response.headers["cache-control"]
        assert all(secret not in response.text for secret in (
            "synthetic@", str(intake.id), str(item.bucket_id), "private.pdf", "9134567890123456789", item.session_hash
        ))
        cohort, = response.json()["rows"]
        assert cohort["starts"] == 15 and cohort["source"] == "google_search"
        stages = cohort["milestones"]
        assert stages["verified"] == {"reached": 15, "median_minutes": 1}
        assert stages["plaid"] == {"reached": 10, "median_minutes": 5}
        assert stages["manual"]["reached"] == 10 and stages["bank"]["reached"] == 10
        for key in ("statements", "owner_ids", "submitted", "reviewed", "funded"):
            assert stages[key]["reached"] == 5
        assert stages["reviewed"]["median_minutes"] == 30
        assert stages["funded"]["median_minutes"] == 60
        assert cohort["gaps"]["bank"] == cohort["gaps"]["statements"] == 5
        assert sum(cohort["gaps"].values()) == 10
    deliveries.assert_not_awaited()


async def test_small_cells_fallback_and_missing_history(setup_offer):  # noqa: F811
    app, db, _, _, _ = setup_offer
    for n in range(12):
        item, _, _ = await draft(db, tags=None, history=n == 0, submitted=n == 1)
        item.verification = {"flow": "sms_first", "sms_fallback": True}
        item.email_verified_at = at(10) if n < 6 else None
        item.sms_verified_at = None if n == 11 else at(3)
    for _ in range(5):
        await draft(db, tags={**META, "ad_metadata": {"site_source": "ig"}})
        await draft(db, tags=None, source="organic")
    await draft(db)
    await db.commit()
    async with browser(app) as client:
        response = await client.get(PATH, params=DATES)
        assert response.status_code == 200
        body = response.json()
        assert body["small_groups_hidden"] and "google_search" not in response.text
        cohorts = {row["source"]: row for row in body["rows"]}
        assert set(cohorts) == {"instagram", "unknown", "organic"}
        row = cohorts["unknown"]
        assert row["milestones"]["verified"] is None and row["milestones"]["submitted"] is None
        assert row["milestones"]["verification"] == {"reached": 6, "median_minutes": 10}
        assert row["milestones"]["business"] is None and "business" in row["unavailable"]
        assert set(row["gaps"].values()) == {None}
        assert (await client.get(PATH, params={**DATES, "timezone": "UTC"})).status_code == 422
        assert (await client.get(PATH, params={"date_from": "2026-12-04", "date_to": str(DAY)})).status_code == 422


async def test_ez_starts_with_verified_save_only(setup_offer):  # noqa: F811
    app, db, _, _, _ = setup_offer
    for i in range(11):
        db.add(EzTermDraft(
            expires_at=at(60), saved_at=at(5) if i < 10 else None, email_verified_at=at(1),
            submitted_at=at(20) if i < 5 else None, encrypted_answers=b"never-include-answers"
        ))
    db.add(EzTermDraft(expires_at=at(60), saved_at=at(2)))
    await db.commit()
    async with browser(app) as client:
        response = await client.get(PATH, params=DATES)
        assert "never-include" not in response.text
        row, = response.json()["rows"]
        assert row["product"] == "ez_term" and row["starts"] == 10 and row["source"] == "unknown"
        assert row["milestones"]["submitted"] == {"reached": 5, "median_minutes": 15}
        assert "plaid" not in row["milestones"] and not row["gaps"]


@pytest.mark.parametrize("role", [Role.CLIENT, Role.BROKER, Role.DEALER_PARTNER, Role.FIELD_REP])
async def test_restricted_roles_have_no_funnel(setup_offer, role):  # noqa: F811
    app, _, deliveries, _, actor = setup_offer
    actor.role = role
    async with browser(app) as client:
        result = await client.get(PATH, params=DATES)
        assert result.status_code == 403 and "milestones" not in result.text
        actor.role = Role.SUPER_ADMIN
        actor.account_status = "suspended"
        assert (await client.get(PATH, params=DATES)).status_code == 403
    deliveries.assert_not_awaited()


async def test_real_start_retry_and_verification_do_not_duplicate(setup_offer):  # noqa: F811
    app, _, deliveries, _, _ = setup_offer
    for n in range(5):
        async with browser(app) as client:
            start = {
                "contact": {"email": f"start{n}@example.com", "phone": f"202555019{n}"},
                "quick_start": {"first_name": "Ava", "last_name": "Reed", "business_name": "Synthetic Inc."},
                "amount_requested": 75000, "source_path": "/ultraflex",
                "privacy_acknowledged": True, "verification_flow": "sms_first",
                "application_flow": "banking_first", "campaign_attribution": SEARCH,
            }
            response = await client.post(URL + "/start", json=start)
            assert response.status_code == 200, response.text
            assert (await client.post(URL + "/start", json=start)).status_code == 200
            await verify(client, deliveries, "sms", code_length=4)
    async with browser(app) as client:
        today = datetime.now(UTC).date()
        row, = (await client.get(PATH, params={
            "date_from": str(today - timedelta(days=1)), "date_to": str(today + timedelta(days=1))
        })).json()["rows"]
        assert row["source"] == "google_search" and row["starts"] == 5
        assert row["milestones"]["verified"]["reached"] == 5 and row["gaps"]["access"] == 5
        assert row["milestones"]["submitted"]["reached"] == 0


def test_postgres_projection_is_slim_and_period_scoped():
    sql = str(service._staged_query(PERIOD, sqlite=False).compile(dialect=postgresql.dialect()))
    assert "jsonb_path_query_array" in sql and "public_underwriting_intakes.created_at >=" in sql
    assert all(key not in sql for key in ("encrypted_", "session_hash", "ultraflex_drafts.full_name", "intakes.email"))
