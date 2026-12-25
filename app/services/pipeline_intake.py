"""Link website requests to the normal intake without granting room access or sending client mail."""

import secrets
from uuid import uuid4

from sqlalchemy import select

from app.models.activity import Activity
from app.models.application_profile import ApplicationProfile as Profile
from app.models.blueprint import BlueprintSnapshot
from app.models.bucket import Bucket
from app.models.client import Client
from app.models.public_underwriting_intake import PublicUnderwritingIntake as Intake
from app.models.working_capital_alert import WorkingCapitalAlert as Alert
from app.models.working_capital_review import WorkingCapitalReview as Review
from app.services import working_capital_alerts as alerts
from app.services.application_pages import WORKING_PAGE, form_attribution

PROGRAM = "quidity_working_capital"
PROGRAM_NAME = "Quidity Direct Working Capital"


def working_intake(data, client_id, bucket_id, *, path=None, received_at=None):
    locale = "es" if data.get("locale") == "es" else "en"
    amount = data.get("requested_amount")
    return Intake(
        id=uuid4(),
        token_hash=secrets.token_hex(32),
        client_id=client_id,
        bucket_id=bucket_id,
        variant="main_street_v1",
        source_kind="public_form",
        source_detail=PROGRAM_NAME,
        referral_source=PROGRAM,
        preferred_language=locale,
        full_name=data["full_name"],
        business_name=data["business_name"],
        email=data["email"],
        phone=data.get("phone"),
        loan_purpose=PROGRAM_NAME,
        requested_loan_amount=amount if amount and 0 < amount <= 999_999_999_999.99 else None,
        intake_state={
            "source": PROGRAM,
            "signup_attribution": form_attribution(
                "working", path, fallback=("/es" if locale == "es" else "") + WORKING_PAGE
            ),
            "funding_intent": "working_capital",
            "requested_funding_program": {"program_key": PROGRAM, "name": PROGRAM_NAME},
            "messages": [],
        },
        **({"created_at": received_at, "updated_at": received_at} if received_at else {}),
    )


def public_playbooks():
    return (
        select(Intake)
        .join(Bucket, Bucket.id == Intake.bucket_id)
        .join(Profile, Profile.intake_id == Intake.id)
        .where(
            *alerts._open_file(),
            Intake.source_kind == "public_form",
            Intake.referral_source == "capital_blueprint",
            Intake.intake_state["experience_mode"].as_string() == "blueprint",
            Profile.dealer_id.is_(None),
        )
    )


async def reconcile_pipeline_leads(db):
    """Idempotent release catch-up. The caller controls the transaction."""
    counts = dict(linked=0, working_capital=0, playbook_signup=0, playbook_completed=0, conflicts=0)
    stmt = (
        select(Review, Profile, Client.email)
        .join(Profile, Profile.id == Review.profile_id)
        .join(Client, Client.id == Profile.client_id)
        .join(Bucket, Bucket.id == Profile.primary_bucket_id)
        .where(
            Review.consent["disclosure"].as_string() == "working-capital-contact-v1",
            Profile.funding_category == PROGRAM,
            Profile.dealer_id.is_(None),
            Profile.client_id.is_not(None),
            Profile.underwriting_status.not_in(alerts._CLOSED),
            Bucket.archived_at.is_(None),
            Bucket.status.not_in(alerts._CLOSED),
        )
        .with_for_update(of=[Review, Profile, Client])
    )
    for review, profile, email in (await db.execute(stmt)).all():
        if not profile.intake_id:
            # Never repopulate a staff-corrected address from a stale submission.
            submitted = str(review.applicant_data.get("email") or "").strip().casefold()
            if (
                not submitted
                or submitted != (email or "").strip().casefold()
                or await db.scalar(
                    select(Intake.id).where(Intake.bucket_id == profile.primary_bucket_id)
                )
            ):
                counts["conflicts"] += 1
                continue
            intake = working_intake(
                review.applicant_data,
                profile.client_id,
                profile.primary_bucket_id,
                received_at=review.created_at,
            )
            db.add(intake)
            await db.flush()
            profile.intake_id = intake.id
            db.add(
                Activity(
                    actor_label="system",
                    kind="working_capital.pipeline_linked",
                    summary="Existing website working capital review linked to Pipeline",
                    payload={"review_id": str(review.id), "intake_id": str(intake.id)},
                )
            )
            counts["linked"] += 1
            await db.flush()
        if (
            review.status == "received"
            and not await db.scalar(select(Alert.id).where(Alert.review_id == review.id))
            and await db.scalar(
                alerts._pending().where(
                    Review.id == review.id,
                    Intake.client_id == profile.client_id,
                    Intake.bucket_id == profile.primary_bucket_id,
                )
            )
        ):
            alerts.queue_receipt(db, review)
            counts["working_capital"] += 1
    for intake in (await db.scalars(public_playbooks().with_for_update(of=Intake))).unique():
        completed = bool(
            await db.scalar(
                select(BlueprintSnapshot.id)
                .where(
                    BlueprintSnapshot.intake_id == intake.id,
                    BlueprintSnapshot.pdf_status != "waiting_evidence",
                )
                .limit(1)
            )
        )
        if await alerts.queue_playbook(db, intake.id, completed=completed):
            counts["playbook_completed" if completed else "playbook_signup"] += 1
    await db.flush()
    return counts
