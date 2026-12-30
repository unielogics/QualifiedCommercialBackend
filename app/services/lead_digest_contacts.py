"""Project contact-only events for an already authorized staff digest."""

from datetime import UTC, datetime

from sqlalchemy import String, and_, case, cast, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.activity import Activity
from app.models.application_profile import ApplicationProfile as Profile
from app.models.arf_channel import ARFReferral as Referral
from app.models.bucket import Bucket
from app.models.client import Client
from app.models.resource_assessment import ResourceAssessment as Assessment
from app.services.lead_activity_counts import contact_request_filter
from app.services.lead_digest import LeadRow, clean_name, internal_contact, public_page
from app.services.working_capital_alerts import _CLOSED

_REQUESTS = {
    "resource.lead_received": "Business funding check · contact request",
    "mca.lead_received": "Merchant cash advance · contact request",
    "arf.referral_captured": "Business financing · contact request",
    "merchant_processing.fee_review": "Merchant fee review · contact request",
    "tax_funding_readiness.requested": "Tax and funding readiness · contact request",
}


def _matches(column, field):
    # Event IDs are text, PostgreSQL UUIDs contain hyphens and SQLite strips them.
    # Do not cast the event payload to UUID, as a malformed value could block mail.
    return func.replace(cast(column, String), "-", "") == func.replace(field, "-", "")


async def contact_rows(
    db: AsyncSession, start: datetime, end: datetime, limit: int
) -> list[LeadRow]:
    """One row per request, even for repeat contacts. Never join on a name or address."""
    if limit <= 0:
        return []
    resource = Activity.kind == "resource.lead_received"
    mca = Activity.kind == "mca.lead_received"
    referral = Activity.kind.in_(
        (
            "arf.referral_captured",
            "merchant_processing.fee_review",
            "tax_funding_readiness.requested",
        )
    )
    profile = Activity.payload["profile_id"].as_string()
    assessment = Activity.payload["assessment_id"].as_string()
    # A profile is not a unique constraint on referrals. Ambiguous records
    # must neither multiply events nor attach the wrong campaign to a client.
    single = (
        select(func.count(Referral.id))
        .where(Referral.profile_id == Profile.id)
        .correlate(Profile)
        .scalar_subquery()
    )
    rows = await db.execute(
        select(
            Activity.occurred_at,
            Activity.kind,
            Activity.client_id,
            func.coalesce(
                Assessment.contact["name"].as_string(), Referral.full_name, Client.name
            ).label("person"),
            case(
                (resource, Assessment.contact["business_name"].as_string()),
                (mca, Client.lead_intake["business_name"].as_string()),
                else_=Referral.business_name,
            ).label("business"),
            case(
                (resource, Activity.payload["attribution"]["page"].as_string()),
                (mca, Client.lead_intake["attribution"]["page"].as_string()),
                else_=Referral.attribution["page"].as_string(),
            ).label("page"),
            Activity.actor_label.in_(
                ("public_resource", "public_mca_lead", "public_referral")
            ).label("public"),
            internal_contact(Client.email).label("internal"),
        )
        .select_from(Activity)
        .join(Client, Client.id == Activity.client_id)
        .outerjoin(
            Assessment,
            and_(resource, Assessment.client_id == Client.id, _matches(Assessment.id, assessment)),
        )
        .outerjoin(
            Profile, and_(referral, Profile.client_id == Client.id, _matches(Profile.id, profile))
        )
        .outerjoin(Bucket, Bucket.id == Profile.primary_bucket_id)
        .outerjoin(Referral, and_(Referral.profile_id == Profile.id, single == 1))
        .where(
            Activity.occurred_at >= start,
            contact_request_filter(end),
            Activity.kind.in_(_REQUESTS),
            or_(
                ~referral,
                profile.is_(None),
                # The public referral writer creates a non-dealer profile and bucket.
                # Exclude training/dealer, archived, orphaned and cross-client records.
                and_(
                    Profile.dealer_id.is_(None),
                    Profile.underwriting_status.not_in(_CLOSED),
                    Bucket.archived_at.is_(None),
                    Bucket.status.not_in(_CLOSED),
                ),
            ),
        )
        .order_by(Activity.occurred_at.desc(), Activity.id.desc())
        .limit(limit)
    )
    return [
        LeadRow(
            when=row.occurred_at.replace(tzinfo=row.occurred_at.tzinfo or UTC).astimezone(UTC),
            event=_REQUESTS[row.kind],
            name=clean_name(row.person, person=True),
            business=clean_name(row.business),
            path=f"/clients/{row.client_id}",
            channel="QC website" if row.public else None,
            page=public_page(row.page),
            internal=bool(row.internal),
        )
        for row in rows
    ]
