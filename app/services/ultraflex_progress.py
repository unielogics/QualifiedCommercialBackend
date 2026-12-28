"""Saved UltraFlex milestones for already-scoped staff files. No provider calls."""

from datetime import datetime
from decimal import Decimal, InvalidOperation

from sqlalchemy import func, select

from app.models.bucket import BucketFile, BucketRequestedDocument
from app.models.ultraflex_draft import UltraFlexDraft
from app.schemas.ultraflex_draft import known_guide
from app.services import ultraflex_verification as verification
from app.services.person_names import is_person_name, is_person_name_pair
from app.services.pilot_campaign_attribution import google_search_labels

PROGRESS_KEY = "ultraflex_draft_progress"
GUIDE_KEY = "ultraflex_guide_source"
STEPS = (
    "contact", "business", "verification", "pin", "statements",
    "banking", "applicant", "owners", "loan", "submitted",
)


def without_staff_metadata(state):
    """Do not copy first-party guide or milestones to AI context or loan handoff snapshots."""
    if not isinstance(state, dict):
        return state
    signup = state.get("signup_attribution")
    has_ad_metadata = isinstance(signup, dict) and "ad_metadata" in signup
    if not (GUIDE_KEY in state or PROGRESS_KEY in state or has_ad_metadata or "field_desk_handoff" in state):
        return state
    shared = {key: value for key, value in state.items() if key not in {GUIDE_KEY, "field_desk_handoff"}}
    if isinstance(signup, dict):
        # Keep the form path. Ad metadata on every funnel and guide-assisted
        # Search stay within the restricted first-party reporting surface.
        labels = google_search_labels() if GUIDE_KEY in state else {}
        shared["signup_attribution"] = {
            key: value for key, value in signup.items() if key != "ad_metadata" and key not in labels
        }
    if isinstance(shared.get(PROGRESS_KEY), dict):
        shared[PROGRESS_KEY] = {
            key: value for key, value in shared[PROGRESS_KEY].items() if key != "saved_steps"
        }
    return shared


def confirmed_applicant(verification_state):
    """A legacy product label cannot serve as the applicant confirmation."""
    applicant = verification_state.get("applicant")
    if isinstance(applicant, dict) and is_person_name_pair(applicant.get("first_name"), applicant.get("last_name")):
        return applicant
    return None


def _complete_roster(owners):
    """A contact roster only. Private identity, licenses and consent are separate gates."""
    if not owners or len(owners) > 25:
        return False
    emails = set()
    total = Decimal(0)
    for owner in owners:
        if not owner.get("phone") or not owner.get("email"):
            return False
        if not is_person_name_pair(owner.get("first_name"), owner.get("last_name")):
            return False
        emails.add(owner["email"].casefold())
        percentage = Decimal(str(owner.get("ownership_percentage")))
        if not 0 < percentage <= 100:
            return False
        total += percentage
    return total == 100 and len(emails) == len(owners)


def saved_steps(draft, intake_state):
    """Never derive completion from screen index, elapsed time or marketing attribution."""
    if draft.submitted_at:
        return list(STEPS)
    verification_state = draft.verification or {}
    if verification.is_sms_first(draft):
        verified = draft.email_verified_at if verification.primary_channel(draft) == "email" else draft.sms_verified_at
    else:
        verified = draft.email_verified_at and draft.sms_verified_at
    if verification_state.get("application_flow") == "banking_first":
        applicant = confirmed_applicant(verification_state) and draft.applicant_role
        banking = verification_state.get("banking_complete") and verification_state.get("bank_outcome") in (
            "prequalified", "review_needed",
        )
    else:
        applicant = is_person_name(draft.full_name) and draft.applicant_role
        case = intake_state.get("ultraflex_application") or {}
        assessment = (case.get("evidence") or {}).get("assessment") or {}
        choices = [c for c in assessment.get("account_choices") or [] if c.get("verified") and c.get("key")]
        banking = case.get("bank_outcome") in ("prequalified", "review_needed") and (
            len(choices) <= 1 or case.get("operating_account_key")
        )
    try:
        roster = _complete_roster(draft.owners)
    except (InvalidOperation, TypeError, AttributeError):
        roster = False
    loan = draft.loan or {}
    try:
        loan_complete = (
            50000 <= Decimal(str(loan.get("amount_requested"))) <= 250000
            and 10000 <= Decimal(str(loan.get("annual_revenue"))) <= 50000000
            and loan.get("purpose") and loan["purpose"] in (loan.get("use_of_funds") or [])
        )
    except (InvalidOperation, TypeError):
        loan_complete = False
    # The PDF milestone is rechecked at read time, including after Plaid imports or deletions.
    checks = {
        "contact": draft.email and draft.phone,
        "business": (draft.business or {}).get("confirmed") is True,
        "verification": verified,
        "pin": draft.room_link_id and draft.pin_configured_at,
        "banking": banking,
        "applicant": applicant,
        "owners": roster,
        "loan": loan_complete,
    }
    return [key for key, complete in checks.items() if complete]


async def _statement_buckets(db, bucket_ids):
    """Match the original PDF requirement at /draft/submit, without reading file content."""
    if not bucket_ids:
        return set()
    files = BucketFile
    slots = BucketRequestedDocument
    query = (
        select(files.bucket_id)
        .outerjoin(slots, (slots.id == files.requested_document_id) & (slots.bucket_id == files.bucket_id))
        .where(
            files.bucket_id.in_(bucket_ids), files.deleted_at.is_(None),
            files.status == "uploaded", files.content_type == "application/pdf",
            files.plaid_statement_id.is_not(None) | (
                (files.source_detail == "UltraFlex staged application")
                & (slots.requirement_key == "ultraflex_staged_bank_statement")
            ),
        )
        .group_by(files.bucket_id)
        .having(func.count(func.distinct(files.content_hash)) >= 3)
    )
    return set(await db.scalars(query))


async def staff_progress(db, intakes):
    """Batch historical fallback without mutating old leads or reading identity documents."""
    staged = {}
    for intake in intakes:
        state = getattr(intake, "intake_state", None) or {}
        if state.get("experience_mode") == "ultraflex_staged" and isinstance(state.get(PROGRESS_KEY), dict):
            staged[intake.id] = intake
    if not staged:
        return {}
    steps = {}
    for key, row in staged.items():
        state = row.intake_state
        # This server-owned receipt also covers old submissions predating saved_steps.
        if (state.get("ultraflex_application") or {}).get("submitted_at"):
            steps[key] = list(STEPS)
        else:
            steps[key] = state[PROGRESS_KEY].get("saved_steps")
    historical = [key for key, saved in steps.items() if not isinstance(saved, list)]
    if historical:
        d = UltraFlexDraft
        drafts = await db.execute(select(
            d.intake_id, d.bucket_id, d.submitted_at, (d.email != "").label("email"),
            (d.phone != "").label("phone"), d.applicant_role, d.full_name,
            d.verification, d.email_verified_at, d.sms_verified_at,
            d.room_link_id, d.pin_configured_at, d.business, d.owners, d.loan,
        ).where(d.intake_id.in_(historical)))
        for draft in drafts:
            intake = staged[draft.intake_id]
            if draft.bucket_id == intake.bucket_id:
                steps[intake.id] = saved_steps(draft, intake.intake_state)
    documents = await _statement_buckets(db, {
        staged[key].bucket_id for key, saved in steps.items()
        if isinstance(saved, list) and "pin" in saved and "submitted" not in saved
    })
    result = {}
    for key, intake in staged.items():
        progress = intake.intake_state[PROGRESS_KEY]
        details = {}
        guide = known_guide(intake.intake_state.get(GUIDE_KEY))
        if guide:
            details["guide_source"] = guide
        if isinstance(steps[key], list):
            completed = {step for step in STEPS if step in steps[key]}
            if "submitted" not in completed:
                # A final bank recheck can report a non-match without a fresh draft sync.
                case = intake.intake_state.get("ultraflex_application") or {}
                if case.get("bank_outcome") in ("not_matched", "pending") or case.get("enhanced_program"):
                    completed.discard("banking")
                if intake.bucket_id in documents:
                    completed.add("statements")
                else:
                    completed.discard("statements")
            details.update(
                completed_steps=[step for step in STEPS if step in completed],
                completion_pct=100 * len(completed) // len(STEPS),
            )
        for flag in ("email_verified", "sms_verified"):
            if isinstance(progress.get(flag), bool):
                details[flag] = progress[flag]
        if "submitted" in details.get("completed_steps", []):
            details["progress_stage"] = "submitted"
        elif progress.get("stage") in ("started", "verification", "pin", "business", "banking", "application", "enhanced", "submitted"):
            details["progress_stage"] = progress["stage"]
        try:
            details["last_saved_at"] = datetime.fromisoformat(progress["last_saved_at"]).isoformat()
        except (KeyError, TypeError, ValueError):
            pass
        result[key] = details
    return result
