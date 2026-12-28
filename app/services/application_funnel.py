"""Staff-only snapshot of recorded application milestones. No browser or provider events.

A file cohort starts on its original intake date. Matched spend, visits and CTA
clicks belong to the separate *landing-date* offer report and cannot divide
these counts. In particular a new draft is not a submission or a qualified lead.
"""

from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import UTC, datetime
from statistics import median
from types import SimpleNamespace
from typing import Literal
from uuid import UUID

from pydantic import BaseModel
from sqlalchemy import JSON, and_, case, func, literal_column, or_, select, type_coerce
from sqlalchemy.dialects.postgresql import JSONB

from app.dealer_os.services import plaid_client
from app.models.application_profile import ApplicationPlaidItem
from app.models.application_profile import ApplicationProfile as Profile
from app.models.bucket import Bucket
from app.models.bucket import BucketFile as File
from app.models.bucket import BucketRequestedDocument as Slot
from app.models.payments import ActualFundingConfirmation as Funding
from app.models.public_underwriting_intake import PublicUnderwritingIntake as Intake
from app.models.ultraflex_draft import UltraFlexDraft as Draft
from app.schemas.file_overview import FileOverviewPeriod
from app.services.pilot_campaign_attribution import intake_acquisition
from app.services.ultraflex_owner_authorizations import OWNER_LICENSE

MIN_GROUP = 5
Source = Literal["google_search", "google_pmax", "meta", "facebook", "instagram",
                 "direct", "organic", "referral", "unknown"]
Stage = Literal["verified", "verification", "access", "business", "bank", "plaid", "manual", "statements", "bank_check",
                "roster", "owner_ids", "submitted", "reviewed", "funded"]
Gap = Literal["verified", "verification", "access", "business", "bank", "statements", "bank_check", "roster", "owner_ids",
              "submitted", "other"]
STAGES = ("verified", "verification", "access", "business", "bank", "plaid", "manual", "statements", "bank_check",
          "roster", "owner_ids", "submitted", "reviewed", "funded")
GATES = ("verified", "verification", "access", "business", "bank", "statements", "bank_check", "roster", "owner_ids")
EZ_STAGES = ("verified", "submitted", "reviewed", "funded")
# Only strict subsets of another observed count. Stage order alone does not
# prove containment (for example a later Plaid disconnection is possible).
_PARENTS = {"reviewed": "submitted", "verification": "verified",
            "plaid": "bank", "manual": "bank", "statements": "bank"}


class Milestone(BaseModel):
    reached: int
    median_minutes: int | None = None


class Cohort(BaseModel):
    product: Literal["ultraflex", "ez_term"]
    source: Source
    starts: int
    milestones: dict[Stage, Milestone | None]
    unavailable: list[Stage]
    gaps: dict[Gap, int | None]


class FunnelReport(BaseModel):
    period: FileOverviewPeriod
    minimum: int = MIN_GROUP
    small_groups_hidden: bool
    rows: list[Cohort]


def _utc(value):
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value)
        except ValueError:
            return None
    if isinstance(value, datetime):
        return value.replace(tzinfo=value.tzinfo or UTC).astimezone(UTC)
    return None


def _first(*values):
    return min((at for value in values if (at := _utc(value))), default=None)


def _hide(count, total):
    # Suppress both sides of a small cell, including complements inferred from totals.
    return 0 < count < MIN_GROUP or 0 < total - count < MIN_GROUP


@dataclass
class _Counts:
    starts: int = 0
    reached: Counter = field(default_factory=Counter)
    gaps: Counter = field(default_factory=Counter)
    unavailable: set = field(default_factory=set)
    times: dict = field(default_factory=lambda: defaultdict(list))

    def record(self, started, milestones, *, diverted=False):
        self.starts += 1
        for key, value in milestones.items():
            if value:
                self.reached[key] += 1
                stamp = _utc(value)
                if stamp and stamp >= started:
                    self.times[key].append((stamp - started).total_seconds())
        if not milestones["submitted"]:
            # Only one first missing checkpoint. Order is diagnostic, not a
            # browser click path. Other programs and closed files stay separate.
            missing = next((k for k in GATES if k in milestones and not milestones[k]), "submitted")
            self.gaps["other" if diverted else missing] += 1

    def summary(self, product, source):
        stages = STAGES if product == "ultraflex" else EZ_STAGES
        milestones = {}
        for key in stages:
            count = self.reached[key]
            times = self.times[key]
            parent = _PARENTS.get(key)
            protected = _hide(count, self.starts) or (parent and _hide(count, self.reached[parent]))
            milestones[key] = None if key in self.unavailable or protected else Milestone(
                reached=count,
                median_minutes=round(median(times) / 60) if len(times) >= MIN_GROUP else None,
            )
        gaps = {}
        if product == "ultraflex":
            unfinished = self.starts - self.reached["submitted"]
            # Suppress all breakdowns if the denominator is protected, and a
            # second nonempty cell if subtracting from it could reveal one gap.
            for key in (*GATES, "submitted", "other"):
                count = self.gaps[key]
                gaps[key] = None if milestones["submitted"] is None or _hide(count, unfinished) else count
            residual = unfinished - sum(n for n in gaps.values() if n is not None)
            if list(gaps.values()).count(None) == 1 or 0 < residual < MIN_GROUP:
                visible = [k for k, count in gaps.items() if count]
                if visible:
                    gaps[min(visible, key=gaps.get)] = None
        return Cohort(product=product, source=source, starts=self.starts, milestones=milestones,
                      unavailable=sorted(self.unavailable), gaps=gaps)


def _owner_slots(sqlite):
    # Project roster IDs only. Never select names, SSNs, account details, files
    # or the verification JSON containing the contact challenge.
    if sqlite:
        items = func.json_each(Draft.owners).table_valued("value")
        return type_coerce(
            select(func.json_group_array(func.json_extract(items.c.value, "$.id")))
            .select_from(items).correlate(Draft).scalar_subquery(), JSON
        )
    return func.jsonb_path_query_array(Draft.owners, literal_column("'$[*].id'"), type_=JSONB)


def _outcomes():
    # Only the profile owned by the original file can confirm a funded loan.
    # An underwriting status or a prequalification flag alone proves neither.
    funding = (select(func.min(Funding.confirmed_at)).where(
        Funding.application_profile_id == Profile.id,
        Funding.superseded_at.is_(None), Funding.actual_funded_amount > 0,
    ).correlate(Profile).scalar_subquery())
    staff = case((Profile.underwriting_updated_by_user_id.is_not(None), Profile.underwriting_updated_at))
    return staff.label("staff"), funding.label("funded")


def _staged_query(period, *, sqlite):
    state = Intake.intake_state
    case_data = state["ultraflex_application"]
    roster_size = func.json_array_length(Draft.owners) if sqlite else case(
        (func.jsonb_typeof(Draft.owners) == "array", func.jsonb_array_length(Draft.owners)),
    )
    return (
        select(
            Intake.created_at.label("started"), Intake.source_kind,
            state["signup_attribution"].label("tags"),
            Draft.bucket_id, Draft.profile_id, Draft.email_verified_at, Draft.sms_verified_at,
            Draft.verification["flow"].as_string().label("flow"),
            Draft.verification["sms_fallback"].label("fallback"),
            Draft.pin_configured_at, _owner_slots(sqlite).label("slots"), roster_size.label("roster_size"),
            Draft.submitted_at, case_data["submitted_at"].as_string().label("receipt"),
            case_data["result_recorded_at"].as_string().label("decision"),
            case_data["release"]["at"].as_string().label("released"),
            case_data["bank_outcome"].as_string().label("outcome"),
            case_data["evidence"]["checked_at"].as_string().label("bank_time"),
            state["ultraflex_draft_progress"]["saved_steps"].label("saved"),
            or_(Bucket.archived_at.is_not(None), Intake.archived_at.is_not(None),
                Intake.outcome_status.in_(("closed", "denied")),
                case_data["enhanced_program"].as_string().is_not(None)).label("diverted"),
            *_outcomes(),
        )
        .select_from(Intake)
        .join(Draft, and_(Draft.intake_id == Intake.id, Draft.bucket_id == Intake.bucket_id))
        .join(Profile, and_(Profile.id == Draft.profile_id, Profile.intake_id == Intake.id))
        .join(Bucket, Bucket.id == Intake.bucket_id)
        .where(
            Intake.created_at >= period.starts_at, Intake.created_at < period.ends_before,
            state["experience_mode"].as_string() == "ultraflex_staged",
            state["blueprint"].as_string().is_(None),
        )
    )


async def _evidence(db, batch):
    # No per-application queries. Reduce to one row per bucket and eligible
    # requirement key. Distinct hashes keep repeated uploads from inflating
    # the three-PDF requirement. Check each live owner slot independently.
    active = dict((await db.execute(
        select(ApplicationPlaidItem.profile_id, func.min(ApplicationPlaidItem.created_at))
        .where(
            ApplicationPlaidItem.profile_id.in_([r.profile_id for r in batch]),
            ApplicationPlaidItem.environment == plaid_client.environment(),
            ApplicationPlaidItem.status == "active",
        ).group_by(ApplicationPlaidItem.profile_id)
    )).all())
    manual = and_(File.source_detail == "UltraFlex staged application",
                  Slot.requirement_key == "ultraflex_staged_bank_statement")
    statement = and_(File.content_type == "application/pdf",
                     or_(File.plaid_statement_id.is_not(None), manual))
    license_file = and_(File.source_detail == "UltraFlex staged application",
                        Slot.requirement_key.startswith(OWNER_LICENSE, autoescape=True))
    files = (await db.execute(
        select(File.bucket_id,
               func.count(func.distinct(File.content_hash)),
               func.count(case((manual, File.id))))
        .outerjoin(Slot, and_(Slot.id == File.requested_document_id, Slot.bucket_id == File.bucket_id))
        .where(File.bucket_id.in_([r.bucket_id for r in batch]), File.status == "uploaded",
               File.deleted_at.is_(None), File.document_version_status == "current", statement)
        .group_by(File.bucket_id)
    )).all()
    matched = defaultdict(set)
    for bucket, slot in await db.execute(
        select(File.bucket_id, Slot.requirement_key)
        .join(Slot, and_(Slot.id == File.requested_document_id, Slot.bucket_id == File.bucket_id))
        .where(File.bucket_id.in_([r.bucket_id for r in batch]), File.status == "uploaded",
               File.deleted_at.is_(None), File.document_version_status == "current", license_file)
        .distinct()
    ):
        matched[bucket].add(slot.removeprefix(OWNER_LICENSE))
    return active, {bucket: (total, manual_count) for bucket, total, manual_count in files}, matched


def _review(submitted, *events):
    if submitted:
        return min((value for event in events if (value := _utc(event)) and value >= submitted), default=None)
    return None


@dataclass
class FileMilestones:
    started: datetime
    acquisition: dict
    reached: dict
    diverted: bool = False
    unavailable: tuple = ()
    profile_id: UUID | None = None


async def ultraflex_milestones(db, period):
    """One normalized staged file for both drop-off and acquisition reporting."""
    stream = await db.stream(_staged_query(period, sqlite=db.get_bind().dialect.name == "sqlite"))
    async for batch in stream.partitions(400):
        active, statements, licenses = await _evidence(db, batch)
        for row in batch:
            acquisition = intake_acquisition(SimpleNamespace(
                source_kind=row.source_kind, intake_state={
                    "experience_mode": "ultraflex_staged", "signup_attribution": row.tags,
                },
            ))
            plaid = active.get(row.profile_id)
            total, manual = statements.get(row.bucket_id, (0, 0))
            slots = row.slots
            current_ids = bool(
                isinstance(slots, list) and slots and all(isinstance(s, str) and s for s in slots)
                and row.roster_size == len(slots) == len(set(slots)) and set(slots) <= licenses[row.bucket_id]
            )
            submitted = _first(row.submitted_at, row.receipt)
            saved = row.saved if isinstance(row.saved, list) else []
            cleared = row.outcome in ("prequalified", "review_needed") and "banking" in saved
            sms, email = _utc(row.sms_verified_at), _utc(row.email_verified_at)
            if row.flow == "sms_first":
                verification = email if row.fallback else sms
            else:
                verification = max(sms, email) if sms and email else None
            history_missing = not isinstance(row.saved, list)
            yield FileMilestones(_utc(row.started), acquisition, {
                "verified": _first(sms, email), "verification": verification,
                "access": row.pin_configured_at, "business": "business" in saved,
                "bank": bool(plaid or manual or total),
                "plaid": plaid, "manual": bool(manual), "statements": total >= 3,
                "bank_check": (_utc(row.bank_time) or True) if cleared else False,
                "roster": "owners" in saved, "owner_ids": current_ids, "submitted": submitted,
                "reviewed": _review(submitted, row.staff, row.released, row.decision),
                "funded": row.funded,
            }, diverted=row.diverted or row.outcome == "not_matched" or history_missing,
                unavailable=("business", "bank_check", "roster") if history_missing else (),
                profile_id=row.profile_id)


async def ez_milestones(db, period):
    from app.models.ez_term_draft import EzTermDraft as Ez

    # A verification request by itself can be a resume attempt without a file.
    # Only a saved draft enters this group. Never infer direct or paid traffic.
    rows = await db.stream(
        select(Ez.saved_at, Ez.submitted_at, Profile.id.label("profile_id"), *_outcomes()).select_from(Ez)
        .outerjoin(Profile, Profile.intake_id == Ez.intake_id)
        .where(Ez.email_verified_at.is_not(None), Ez.saved_at >= period.starts_at, Ez.saved_at < period.ends_before)
    )
    async for row in rows:
        submitted = _utc(row.submitted_at)
        yield FileMilestones(_utc(row.saved_at), {"source": "unknown"}, {
            "verified": True, "submitted": submitted, "reviewed": _review(submitted, row.staff),
            "funded": row.funded,
        }, profile_id=row.profile_id)


async def read_funnel(db, period):
    groups = defaultdict(_Counts)
    for product, reader in (("ultraflex", ultraflex_milestones), ("ez_term", ez_milestones)):
        async for event in reader(db, period):
            cohort = groups[product, event.acquisition["source"]]
            cohort.unavailable.update(event.unavailable)
            cohort.record(event.started, event.reached, diverted=event.diverted)
    data = [counts.summary(*key) for key, counts in groups.items() if counts.starts >= MIN_GROUP]
    return FunnelReport(
        period=period, small_groups_hidden=len(data) < len(groups),
        rows=sorted(data, key=lambda row: (row.product != "ultraflex", -row.starts, row.source)),
    )
