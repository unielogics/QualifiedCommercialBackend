"""Synthetic QC events exercise the real aggregate SQL without any provider."""

from datetime import UTC, datetime, timedelta
from uuid import uuid4
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import select

from app.models.activity import Activity
from app.models.application_profile import ApplicationProfile
from app.models.bucket import BucketActivityLog, BucketAIMessage
from app.models.client_form import ClientFormVersion
from app.models.event import CalendarEvent
from app.models.payments import ActualFundingConfirmation
from app.models.public_underwriting_intake import PublicUnderwritingIntake as Intake
from app.models.ultraflex_draft import UltraFlexDraft
from app.services.lead_activity_counts import contact_request_filter, daily_counts
from app.tests._sqlite_schema import sqlite_session, sqlite_template

# New York spring-forward Sunday contains 23 hours.
EASTERN = ZoneInfo("America/New_York")
START = datetime(2026, 3, 8, 5, tzinfo=UTC)
END = datetime(2026, 3, 9, 4, tzinfo=UTC)
BEFORE = START - timedelta(seconds=1)
LAST = END - timedelta(seconds=1)


@pytest.fixture(scope="module")
def template(tmp_path_factory):
    return sqlite_template(tmp_path_factory, "lead_activity_counts")


@pytest.fixture
async def db(template, tmp_path):
    async with sqlite_session(template, tmp_path) as session:
        yield session


async def report(db):
    return await daily_counts(
        db, starts_at=START.astimezone(EASTERN), ends_before=END.astimezone(EASTERN)
    )


def add_file(db, at=BEFORE, *, client_id=None, source="public_form", **state):
    row = Intake(
        id=uuid4(),
        bucket_id=uuid4(),
        token_hash=uuid4().hex,
        full_name="Synthetic",
        email="same@example.com",
        client_id=client_id,
        intake_state=state,
        source_kind=source,
        created_at=at,
    )
    db.add(row)
    return row


def log(db, action, key, at=START, *, target_type="file"):
    db.add(
        BucketActivityLog(
            bucket_id=uuid4(),
            action=action,
            target_type=target_type,
            target_id=str(key) if key else None,
            created_at=at,
        )
    )


async def test_all_sources_creation_window_and_converted_playbook(db):
    add_file(db, BEFORE, blueprint={})
    add_file(
        db, START, blueprint={"converted_at": START.isoformat()}, experience_mode="application"
    )
    add_file(db, LAST, experience_mode="ultraflex_staged")
    add_file(db, START, source="internal_user")
    add_file(db, LAST, source="dealer_partner")
    add_file(db, LAST, source="client_application")
    add_file(db, END, experience_mode="ultraflex_staged")
    await db.commit()
    assert await report(db) == {
        "new_files": 5,
        "google_pmax_files": 0,
        "google_search_files": 0,
        "playbook_signups": 1,
        "ultraflex_starts": 1,
        "contact_requests": 0,
        "submissions": 0,
        "funding_confirmations": 0,
        "uploads": 0,
        "messages": 0,
        "bookings": 0,
    }


async def test_contact_requests_without_any_file_by_cutoff_and_polling_equivalence(db):
    def contact(kind, client, at=START):
        row = Activity(id=uuid4(), client_id=client, kind=kind, occurred_at=at)
        db.add(row)
        return row.id

    expected = {
        contact(kind, uuid4())
        for kind in (
            "resource.lead_received",
            "mca.lead_received",
            "arf.referral_captured",
            "merchant_processing.fee_review",
            "tax_funding_readiness.requested",
        )
    }
    later = uuid4()
    expected.add(contact("mca.lead_received", later, LAST))
    add_file(db, END, client_id=later)
    for at in (BEFORE, LAST):
        client = uuid4()
        contact("resource.lead_received", client)
        add_file(db, at, client_id=client)
    contact("resource.application_started", uuid4())
    contact("working_capital.received", None)
    contact("mca.lead_received", None)
    contact("mca.lead_received", uuid4(), BEFORE)
    contact("mca.lead_received", uuid4(), END)
    await db.commit()
    polled = await db.scalars(
        select(Activity.id).where(
            Activity.occurred_at >= START, contact_request_filter(END.astimezone(EASTERN))
        )
    )
    assert set(polled) == expected
    assert (await report(db))["contact_requests"] == len(expected)


async def test_dated_submissions_deduplicate_across_channels_on_existing_files(db):
    room, staged, merchant, legacy, real_estate = (add_file(db) for _ in range(5))
    for at in (START, LAST):
        log(db, "application.submitted.application_room", room.id, at, target_type="intake")
    log(db, "application.saved.application_room", uuid4(), target_type="intake")
    log(db, "application.submitted.application_room", uuid4(), END, target_type="intake")
    log(db, "application.submitted.application_room", staged.id, target_type="intake")
    for intake_id, submitted_at in ((staged.id, START), (uuid4(), END), (uuid4(), None)):
        db.add(
            UltraFlexDraft(
                id=uuid4(),
                intake_id=intake_id,
                email="fake@example.com",
                phone="2025550100",
                locale="en",
                session_hash=uuid4().hex,
                session_expires_at=END,
                expires_at=END,
                created_at=BEFORE,
                submitted_at=submitted_at,
            )
        )
    for kind, intake_id, at in (
        ("merchant.application_submitted", merchant.id, LAST),
        ("merchant.application_submitted", merchant.id, START),
        ("small_business_loan.requested", legacy.id, START),
        ("small_business_loan.requested", uuid4(), BEFORE),
        ("merchant.application_draft", uuid4(), START),
    ):
        db.add(Activity(kind=kind, payload={"intake_id": str(intake_id)}, occurred_at=at))
    for role, file_id in (("client", real_estate.id), ("desk", uuid4())):
        profile = ApplicationProfile(id=uuid4(), intake_id=file_id)
        db.add(profile)
        form_id = uuid4()
        for version in (1, 2):
            db.add(
                ClientFormVersion(
                    profile_id=profile.id,
                    form_id=form_id,
                    submitted_by=role,
                    number=version,
                    schema_version="v1",
                    body_sha256="0" * 64,
                    pdf_sha256="0" * 64,
                    created_at=START,
                )
            )
    await db.commit()
    counts = await report(db)
    assert counts["new_files"] == 0
    assert counts["submissions"] == 5
    assert await report(db) == counts


async def test_funding_by_confirmation_time_excludes_approval_and_superseded(db):
    approved = ApplicationProfile(id=uuid4(), underwriting_status="approved", created_at=START)
    db.add(approved)
    corrected = uuid4()
    for profile_id, at, version, superseded_at in (
        (approved.id, START, 1, LAST),
        (corrected, START, 1, LAST),
        (corrected, LAST, 2, None),
        (uuid4(), START, 1, None),
        (uuid4(), BEFORE, 1, None),
        (uuid4(), END, 1, None),
    ):
        db.add(
            ActualFundingConfirmation(
                application_profile_id=profile_id,
                version=version,
                actual_funding_date=BEFORE.date(),
                actual_funded_amount=1000,
                funding_party_name="Synthetic",
                confirmed_at=at,
                superseded_at=superseded_at,
                created_at=BEFORE,
            )
        )
    await db.commit()
    assert (await report(db))["funding_confirmations"] == 2


async def test_completed_uploads_inbound_chat_and_new_bookings_only(db):
    file_id = uuid4()
    log(db, "dealer_ai_file_uploaded", file_id, START)
    log(db, "file_uploaded", file_id, LAST)
    log(db, "file_uploaded", uuid4(), LAST)
    log(db, "file_uploaded", uuid4(), END)
    log(db, "file_uploaded", None)
    log(db, "admin_file_uploaded", uuid4())
    log(db, "file_upload_started", uuid4())
    for role, sender, audience, at in (
        ("user", "client", "uploader", START),
        ("user", "client", "uploader", END),
        ("user", "operator", "uploader", START),
        ("assistant", None, "uploader", START),
        ("user", "client", "admin", START),
    ):
        db.add(
            BucketAIMessage(
                bucket_id=uuid4(),
                audience=audience,
                role=role,
                sender_kind=sender,
                content="Synthetic",
                created_at=at,
            )
        )
    for kind, at in (
        ("public_booking", START),
        ("dealer_ai_intake", LAST),
        ("funding_review_intake", START),
        ("mca_refinance_intake", LAST),
        ("public_booking", END),
        ("google_pull", START),
        (None, START),
    ):
        db.add(
            CalendarEvent(
                title="Synthetic",
                kind="call",
                external_ref_kind=kind,
                external_ref_id=str(uuid4()),
                starts_at=END + timedelta(days=3),
                created_at=at,
            )
        )
    await db.commit()
    counts = await report(db)
    assert counts["uploads"] == 2
    assert counts["messages"] == 1
    assert counts["bookings"] == 4


async def test_rejects_naive_or_inverted_windows_before_querying():
    for start, end in ((START.replace(tzinfo=None), END), (END, START), (START, START)):
        with pytest.raises(ValueError):
            await daily_counts(None, starts_at=start, ends_before=end)
