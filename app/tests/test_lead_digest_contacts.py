"""Only synthetic, locally stored QC contact events."""

from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest

from app.models.activity import Activity
from app.models.application_profile import ApplicationProfile as Profile
from app.models.arf_channel import ARFReferral
from app.models.bucket import Bucket
from app.models.client import Client
from app.models.public_underwriting_intake import PublicUnderwritingIntake as Intake
from app.models.resource_assessment import ResourceAssessment
from app.services.lead_digest_contacts import contact_rows
from app.tests._sqlite_schema import sqlite_session, sqlite_template

START = datetime(2026, 3, 8, 5, tzinfo=UTC)
END = START + timedelta(hours=23)
LAST = END - timedelta(seconds=1)


@pytest.fixture(scope="module")
def template(tmp_path_factory):
    return sqlite_template(tmp_path_factory, "lead_digest_contacts")


@pytest.fixture
async def db(template, tmp_path):
    async with sqlite_session(template, tmp_path) as session:
        yield session


def client(db, *, name="Sofia Ruiz", **kwargs):
    customer = Client(id=uuid4(), name=name, **kwargs)
    db.add(customer)
    return customer.id


def event(db, customer, kind, when=START, actor=None, **fields):
    db.add(
        Activity(
            client_id=customer,
            occurred_at=when,
            kind=kind,
            actor_label=actor,
            summary="PRIVATE summary",
            payload={"unneeded": "PRIVATE", **fields},
        )
    )


def referral(db, customer, *, archived=False, dealer=False):
    bucket = Bucket(id=uuid4(), name="PRIVATE", archived_at=START if archived else None)
    profile = Profile(
        id=uuid4(),
        primary_bucket_id=bucket.id,
        client_id=customer,
        vertical="main_street",
        dealer_id=uuid4() if dealer else None,
    )
    db.add_all([bucket, profile])
    return profile.id


def referral_data(profile, page):
    return ARFReferral(
        idempotency_key=uuid4().hex,
        profile_id=profile,
        full_name="Sofia Méndez",
        business_name="Verde Supply",
        email="PRIVATE@example.test",
        consented_at=START,
        consent_version="synthetic",
        attribution={"page": page, "campaign": "PRIVATE"},
    )


async def test_contacts_match_daily_window_and_distinct_requests_with_no_intake(db):
    data = {
        "business_name": "Luna Goods",
        "attribution": {
            "page": "/es/merchant-cash-advance",
            "gclid": "PRIVATE",
            "utm_source": "PRIVATE",
        },
    }
    customer = client(
        db, email="PRIVATE@example.test", lead_intake=data, source_channel="mca_funding"
    )
    for when in [START - timedelta(seconds=1), START, LAST, END]:
        event(db, customer, "mca.lead_received", when, "public_mca_lead")
    event(db, customer, "blueprint.screening_created")
    earlier = client(db)
    event(db, earlier, "mca.lead_received")
    for who, at in [(earlier, LAST), (customer, END)]:
        db.add(
            Intake(
                id=uuid4(),
                client_id=who,
                bucket_id=uuid4(),
                token_hash=uuid4().hex,
                full_name="PRIVATE",
                email="PRIVATE@example.test",
                created_at=at,
            )
        )
    await db.commit()

    rows = await contact_rows(db, START, END, 10)
    assert [row.when for row in rows] == [LAST, START]
    assert "PRIVATE" not in repr(rows)
    for row in rows:
        assert row.name == "Sofia Ruiz" and row.business == "Luna Goods"
        assert row.channel == "QC website" and row.page == "/es/merchant-cash-advance"
        assert row.path == f"/clients/{customer}" and "contact request" in row.event
        assert row.internal
    assert await contact_rows(db, START, END, 1) == rows[:1]
    assert not await contact_rows(db, START, END, 0)


async def test_assessment_identity_is_bound_to_request_and_client(db):
    customer, other = client(db), client(db)
    assessment = ResourceAssessment(
        id=uuid4(),
        client_id=customer,
        idempotency_key=uuid4().hex,
        goal="term_loan",
        locale="en",
        resource_id="business_funding_check",
        consent_version="synthetic",
        contact={"name": "Noah Liu", "business_name": "River Designs", "phone": "PRIVATE"},
        answers={"annual_revenue": "PRIVATE"},
        report={"details": "PRIVATE"},
        resource_token_hash="PRIVATE",
        token_expires_at=END,
    )
    db.add(assessment)
    for who, at in [(customer, START), (other, LAST)]:
        event(
            db,
            who,
            "resource.lead_received",
            at,
            "public_resource",
            assessment_id=str(assessment.id),
            attribution={"page": "/business-funding-check"},
        )
    await db.commit()
    wrong, right = await contact_rows(db, START, END, 10)
    assert right.name == "Noah Liu" and right.business == "River Designs"
    assert right.page == "/business-funding-check"
    assert wrong.name == "Sofia Ruiz" and wrong.business is None
    assert "PRIVATE" not in repr([wrong, right])


async def test_untrusted_source_and_legacy_placeholder_do_not_reach_mail(db):
    customer = client(
        db,
        name="UltraFlex applicant",
        lead_intake={
            "business_name": "bad@example.test",
            "attribution": {"page": "https://untrusted.example/token", "utm_source": "google"},
        },
    )
    event(db, customer, "mca.lead_received", actor="unknown")
    await db.commit()
    (row,) = await contact_rows(db, START, END, 1)
    assert not (row.name or row.business or row.page or row.channel)


@pytest.mark.parametrize(
    "kind",
    ["arf.referral_captured", "merchant_processing.fee_review", "tax_funding_readiness.requested"],
)
async def test_referrals_require_the_same_open_public_profile_and_never_multiply(db, kind):
    customer = client(db)
    good = referral(db, customer)
    for profile in (
        good,
        referral(db, customer, archived=True),
        referral(db, customer, dealer=True),
        referral(db, client(db)),
    ):
        db.add(referral_data(profile, "/financing/business-capital"))
        event(db, customer, kind, actor="public_referral", profile_id=str(profile))
    event(db, customer, kind, profile_id="PRIVATE")
    await db.commit()
    (row,) = await contact_rows(db, START, END, 10)
    assert row.name == "Sofia Méndez" and row.business == "Verde Supply"
    assert row.page == "/financing/business-capital" and row.path == f"/clients/{customer}"
    assert "PRIVATE" not in repr(row)

    db.add(referral_data(good, "/merchant-processing"))
    await db.commit()
    (ambiguous,) = await contact_rows(db, START, END, 10)
    assert ambiguous.name == "Sofia Ruiz" and ambiguous.business is None and ambiguous.page is None
