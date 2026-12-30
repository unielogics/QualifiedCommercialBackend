"""Mail-only lead details. No applicant values in the queue, bell or delivery ledger."""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from html import escape
from types import SimpleNamespace
from uuid import UUID

from sqlalchemy import String, and_, case, cast, func, or_, select

from app.config import get_settings
from app.dealer_os.models import DealerBusiness, DealerRepInboxMessage, DealerRepInboxThread
from app.enums import Role
from app.models.application_profile import ApplicationProfile
from app.models.bucket import Bucket
from app.models.concierge import Conversation, ResponseLead
from app.models.message_send import MessageSend
from app.models.pipeline_follow_up import PipelineFollowUp
from app.models.public_underwriting_intake import PublicUnderwritingIntake as Intake
from app.models.ultraflex_draft import UltraFlexDraft
from app.models.user import User
from app.models.working_capital_alert import WorkingCapitalAlert as Alert
from app.models.working_capital_review import WorkingCapitalReview as Review
from app.program_display import ULTRAFLEX_PROGRAM_KEY
from app.services import application_pages, lead_activity_counts
from app.services.email import design
from app.services.local_time import local_stamp
from app.services.person_names import is_person_name
from app.services.pilot_campaign_attribution import intake_acquisition

STAFF_ORIGIN = "https://app.qualifiedcommercial.com"
_LIMIT = 20
_PROGRAMS = {
    ULTRAFLEX_PROGRAM_KEY: "UltraFlex",
    "small_business_ez_term": "EZ Term",
    "small_business_jumbo_term": "Jumbo Term",
    "small_business_secured_mca_refinancing": "Secured MCA refinancing",
}
_SOURCES = {
    "google_search": "Google Search",
    "google_pmax": "Google Performance Max",
    "meta": "Meta",
    "facebook": "Facebook",
    "instagram": "Instagram",
    "organic": "Organic",
    "direct": "Direct",
    "referral": "Referral",
}
_GUIDES = {
    "loan_basics": "Business loan guide",
    "application_checklist": "Application checklist",
    "approval_readiness": "Approval readiness guide",
}
_GUIDE_PAGES = {
    "/academy/how-to-get-a-business-loan",
    "/academy/how-to-apply-for-a-small-business-loan",
    "/academy/how-to-get-approved-for-a-business-loan",
}


@dataclass(frozen=True)
class LeadRow:
    when: datetime
    event: str
    name: str | None
    business: str | None
    path: str
    channel: str | None = None
    page: str | None = None
    note: str | None = None
    internal: bool = False
    verify_identity: bool = False
    restricted: bool = False
    submitted: bool = False
    incomplete: bool = False
    unclaimed: bool = False
    due: datetime | None = None
    connected: datetime | None = None
    staff_delivery: datetime | None = None
    attempted: datetime | None = None
    reply: datetime | None = None
    automated: datetime | None = None
    unread: int = 0
    earlier: bool = False


def clean_name(value: object, *, person: bool = False) -> str | None:
    if not isinstance(value, str) or len(value) > 180:
        return None
    value = unicodedata.normalize("NFKC", value).strip()
    if value.casefold() in {
        "ultraflex application",
        "ultraflex applicant",
        "unknown",
        "not provided",
    }:
        return None
    if not value or any(
        not c.isprintable()
        or not (c.isalnum() or unicodedata.category(c).startswith("M") or c in " -&.,'’()")
        for c in value
    ):
        return None
    if (
        not any(c.isalpha() for c in value)
        or re.search(r"\.\w{2,}", value)
        or sum(c.isdigit() for c in value) >= 7
    ):
        return None
    if person and not is_person_name(value):
        return None
    return " ".join(value.split())


def internal_contact(email):
    """SQL boolean only. A caution on the row, never an address or an identity match."""
    addr = func.lower(func.trim(email))
    return or_(
        *(
            addr.like("%" + suffix)
            for suffix in (
                "@qualifiedcommercial.com",
                "@unielogics.com",
                "@example.com",
                "@example.org",
                ".invalid",
                ".test",
            )
        ),
        select(User.id)
        .where(
            func.lower(User.email) == addr,
            User.role.in_(
                (Role.SUPER_ADMIN, Role.LOAN_EXEC, Role.REGIONAL_MANAGER, Role.FIELD_REP)
            ),
        )
        .exists(),
    )


def public_page(raw: object) -> str | None:
    """Only known static QC destinations. No dynamic slugs, fragments, queries or referrers."""
    path = application_pages.public_path(raw)
    if path:
        base = application_pages._base(path)
        if base in application_pages._PAGES | _GUIDE_PAGES and base != "/foreclosure-bailout":
            return path
    return None


def _utc(t: datetime) -> datetime:
    return t.astimezone(UTC) if t.tzinfo else t.replace(tzinfo=UTC)


def _mail(owner_id):
    # Same owner, profile and bucket lineage as file_communication_unread.
    # This does not consult a mailbox or load any message bodies or subjects.
    m, t, p = DealerRepInboxMessage, DealerRepInboxThread, ApplicationProfile
    return (
        select(
            p.intake_id,
            p.primary_bucket_id,
            func.count().filter(m.read_at.is_(None)).label("unread"),
            func.max(m.created_at).label("reply"),
        )
        .select_from(t)
        .join(m, m.thread_id == t.id)
        .join(p, p.id == t.profile_id)
        .where(
            t.owner_user_id == owner_id,
            t.channel == "email",
            m.direction == "inbound",
            or_(m.profile_id.is_(None), m.profile_id == p.id),
            or_(m.owner_user_id.is_(None), m.owner_user_id == owner_id),
        )
        .group_by(p.intake_id, p.primary_bucket_id)
    ).subquery()


def _with_context(q, mail):
    settings = get_settings()
    # The final mail gate already requires an active, authenticated super admin.
    # Respect the response center and conversation feature switches as well.
    return (
        q.outerjoin(
            mail, and_(mail.c.intake_id == Intake.id, mail.c.primary_bucket_id == Intake.bucket_id)
        )
        .outerjoin(
            ResponseLead,
            and_(
                settings.concierge_enabled,
                settings.lead_response_enabled,
                ResponseLead.intake_id == Intake.id,
            ),
        )
        .outerjoin(
            Conversation, and_(settings.concierge_enabled, Conversation.intake_id == Intake.id)
        )
    )


def _fields(mail):
    state = Intake.intake_state
    lead = ResponseLead
    return (
        Intake.full_name,
        Intake.business_name,
        Intake.source_kind,
        mail.c.unread,
        mail.c.reply,
        Conversation.reply_at,
        lead.connected_at,
        lead.attempted_at,
        lead.assistant_delivered_at,
        lead.due_at,
        and_(lead.status == "open", lead.owner_id.is_(None)).label("unclaimed"),
        and_(
            lead.status == "open",
            lead.connected_at.is_(None),
            ~and_(lead.mode == "assistant", lead.assistant_accepted_at.is_not(None)),
            ~and_(lead.mode == "callback", lead.callback_completed_at.is_not(None)),
        ).label("clock_open"),
        select(func.max(MessageSend.delivered_at))
        .where(
            MessageSend.intake_id == Intake.id,
            MessageSend.context == "pipeline_follow_up",
            MessageSend.status == "delivered",
        )
        .scalar_subquery()
        .label("automatic"),
        select(func.max(MessageSend.delivered_at))
        .where(
            MessageSend.intake_id == Intake.id,
            MessageSend.actor_user_id.is_not(None),
            MessageSend.context != "pipeline_follow_up",
            MessageSend.status == "delivered",
            func.lower(MessageSend.to_email) == func.lower(Intake.email),
        )
        .scalar_subquery()
        .label("staff_delivery"),
        select(User.id)
        .where(
            func.lower(func.trim(User.name)) == func.lower(func.trim(Intake.full_name)),
            User.deleted_at.is_(None),
            User.account_status == "active",
            User.role.in_(
                (Role.SUPER_ADMIN, Role.LOAN_EXEC, Role.REGIONAL_MANAGER, Role.FIELD_REP)
            ),
        )
        .exists()
        .label("staff_name"),
        state["signup_attribution"].label("tags"),
        state["source"].as_string().label("source"),
        state["experience_mode"].as_string().label("mode"),
        state["blueprint"].as_string().like("{%").label("playbook"),
        state["requested_funding_program"]["program_key"].as_string().label("program"),
        (state["small_business_request_hash"].as_string() != "").label("direct_request"),
        state["ultraflex_guide_source"].as_string().label("guide"),
        internal_contact(Intake.email).label("internal"),
        or_(
            Intake.client_contact_suppressed,
            select(PipelineFollowUp.id)
            .where(
                PipelineFollowUp.intake_id == Intake.id, PipelineFollowUp.opted_out_at.is_not(None)
            )
            .exists(),
        ).label("restricted"),
    )


def _latest(*stamps):
    return max((_utc(stamp) for stamp in stamps if stamp), default=None)


def _row(r, when, event, path, *, review=False, **flags) -> LeadRow:
    tags = r.tags if isinstance(r.tags, dict) else {}
    state = {
        "signup_attribution": tags,
        "source": r.source,
        "experience_mode": r.mode,
        "small_business_request_hash": r.direct_request,
    }
    if r.playbook:
        state["blueprint"] = {}
    acquisition = intake_acquisition(SimpleNamespace(intake_state=state, source_kind=r.source_kind))
    source = _SOURCES.get(acquisition["source"])
    if not source and r.source_kind == "public_form":
        source = "QC website · channel unknown"
    if acquisition["evidence"] == "url_tagged":
        source = f"{source} · {acquisition['utm_campaign']} / {acquisition['utm_content']}"
    entry = public_page(tags.get("entry_url"))
    form = None if tags.get("page_inferred") else public_page(tags.get("page"))
    if form in ("/small-business-loans", "/es/small-business-loans"):
        form = None  # legacy fallback for an unknown form
    notes = []
    if r.guide in _GUIDES and not r.playbook:
        notes.append(_GUIDES[r.guide])
    return LeadRow(
        when=_utc(when),
        event=event,
        name=clean_name(r.received_name if review else None, person=True)
        or clean_name(r.full_name, person=True),
        business=clean_name(r.received_business if review else None) or clean_name(r.business_name),
        path=path,
        channel=source,
        page=entry or form,
        note=" · ".join(notes) or None,
        internal=bool(r.internal),
        verify_identity=bool(r.staff_name),
        restricted=bool(r.restricted),
        unread=r.unread or 0,
        reply=_latest(r.reply, r.reply_at),
        automated=_latest(r.automatic, r.assistant_delivered_at),
        connected=r.connected_at,
        staff_delivery=r.staff_delivery,
        attempted=r.attempted_at,
        unclaimed=bool(r.unclaimed and r.clock_open),
        due=r.due_at if r.clock_open else None,
        **flags,
    )


async def pending_rows(db, waiting, playbooks, *, owner_id: UUID) -> list[LeadRow]:
    # The caller passes the exact still-pending, prior-day reminder predicates.
    mail = _mail(owner_id)
    applications = await db.execute(
        _with_context(waiting, mail)
        .add_columns(
            *_fields(mail),
            Review.applicant_data["full_name"].as_string().label("received_name"),
            Review.applicant_data["business_name"].as_string().label("received_business"),
        )
        .order_by(mail.c.unread.desc().nullslast(), Review.created_at, Review.id)
        .limit(_LIMIT)
    )
    rows = [
        _row(r, r.created_at, "Working capital · received", f"/pipeline?review={r.id}", review=True)
        for r in applications
    ]
    # Do not report completion time as signup time or count two milestones as two leads.
    leads = await db.execute(
        _with_context(playbooks, mail)
        .add_columns(*_fields(mail), Alert.kind)
        .order_by(mail.c.unread.desc().nullslast(), Intake.created_at, Intake.id)
        .limit(_LIMIT)
    )
    seen = set()
    for r in leads:
        if r.id in seen:
            continue
        seen.add(r.id)
        event = (
            "Playbook signup · completed"
            if r.kind == "playbook_completed"
            else "Playbook signup · incomplete"
        )
        rows.append(
            _row(
                r,
                r.created_at,
                event,
                f"/pipeline?playbook={r.id}",
                incomplete=r.kind != "playbook_completed",
            )
        )
    return rows


async def daily_rows(db, start, end, *, owner_id: UUID) -> list[LeadRow]:
    from app.services.lead_digest_contacts import contact_rows

    received = lead_activity_counts.submission_events(start, end)
    mail = _mail(owner_id)
    sms, email = UltraFlexDraft.sms_verified_at, UltraFlexDraft.email_verified_at
    verified_at = case(
        (sms.is_(None), email), (email.is_(None), sms), (sms <= email, sms), else_=email
    )
    staged = Intake.intake_state["experience_mode"].as_string() == "ultraflex_staged"
    newly_verified = and_(staged, verified_at >= start, verified_at < end)
    # Aggregate tiles overlap. The list renders a single file with both event times.
    query = (
        select(
            Intake.id,
            Intake.created_at,
            received.c.submitted_at,
            verified_at.label("verified_at"),
            *_fields(mail),
            Review.id.label("review_id"),
            Review.created_at.label("applied_at"),
            Review.applicant_data["full_name"].as_string().label("received_name"),
            Review.applicant_data["business_name"].as_string().label("received_business"),
        )
        .select_from(Intake)
        .join(Bucket, Bucket.id == Intake.bucket_id)
        .outerjoin(UltraFlexDraft, UltraFlexDraft.intake_id == Intake.id)
        .outerjoin(ApplicationProfile, ApplicationProfile.intake_id == Intake.id)
        .outerjoin(DealerBusiness, DealerBusiness.id == ApplicationProfile.dealer_id)
        .outerjoin(
            Review,
            (Review.profile_id == ApplicationProfile.id)
            & (Review.consent["disclosure"].as_string() == "working-capital-contact-v1")
            & (Review.created_at < end),
        )
        .outerjoin(received, received.c.intake_id == func.replace(cast(Intake.id, String), "-", ""))
        .where(
            or_(
                (Intake.created_at >= start) & (Intake.created_at < end),
                received.c.intake_id.is_not(None),
                (Intake.created_at < start) & or_(mail.c.unread > 0, newly_verified),
            ),
            or_(
                Intake.intake_state["experience_mode"]
                .as_string()
                .is_distinct_from("ultraflex_staged"),
                verified_at < end,
                received.c.intake_id.is_not(None),
            ),
            Intake.archived_at.is_(None),
            Intake.delete_requested_at.is_(None),
            Bucket.archived_at.is_(None),
            DealerBusiness.is_training.is_not(True),
            DealerBusiness.archived_at.is_(None),
        )
        .order_by(
            case(
                (mail.c.unread > 0, 0),
                (ResponseLead.status == "open", 1),
                (newly_verified, 2),
                else_=3,
            ),
            func.coalesce(received.c.submitted_at, Intake.created_at).desc(),
            Intake.id,
        )
        .limit(_LIMIT + 1)
    )
    rows = []
    for r in await db.execute(_with_context(query, mail)):
        started = start <= _utc(r.created_at) < end
        submitted = r.submitted_at is not None
        flex = r.mode == "ultraflex_staged"
        verified_now = bool(flex and r.verified_at and start <= _utc(r.verified_at) < end)
        product = "UltraFlex" if flex else _PROGRAMS.get(r.program)
        if r.playbook:
            product = "Funding Playbook"
        if r.review_id:
            product = "Working capital"
        if not started and not submitted and not verified_now:
            event = f"{product or 'QC'} · file opened"
        elif submitted:
            event = f"{product or 'Application'} · submitted"
            if started:
                label = "Signed up" if r.playbook else "Started" if flex else "File opened"
                event += f" · {label} {local_stamp(r.created_at)}"
        elif r.review_id:
            event = "Working capital · received"
        elif r.playbook:
            event = "Funding Playbook · signup"
        elif verified_now:
            event = f"UltraFlex · contact verified · Started {local_stamp(r.created_at)}"
        elif flex:
            event = "UltraFlex · verified start"
        else:
            event = f"{product} · new file" if product else "New QC file"
        event_at = (
            r.submitted_at or r.applied_at or (r.verified_at if verified_now else r.created_at)
        )
        rows.append(
            _row(
                r,
                event_at,
                event,
                f"/files/{r.id}",
                review=bool(r.review_id),
                submitted=submitted,
                earlier=not started and not submitted and not verified_now,
                incomplete=flex and (started or verified_now) and not submitted,
            )
        )
    rows.extend(await contact_rows(db, start, end, _LIMIT + 1))
    return rows


def _staff_path(path: str) -> bool:
    parts = re.fullmatch(
        r"(?:/files/|/clients/|/pipeline\?(?:review|playbook)=)([a-f0-9-]{36})", path
    )
    if not parts:
        return False
    try:
        return str(UUID(parts[1])) == parts[1]
    except ValueError:
        return False


def _age(when, now):
    minutes = int((_utc(now) - _utc(when)).total_seconds() // 60)
    if minutes < 1:
        return "Just now"
    if minutes < 60:
        return f"{minutes} min ago"
    if minutes < 1440:
        return f"{minutes // 60} hr ago"
    days = minutes // 1440
    return f"{days} day{'s' if days > 1 else ''} ago"


def _action(row: LeadRow, now: datetime):
    if row.internal:
        return 6, "Internal / test", "Check the record. Exclude from outreach."
    if row.verify_identity:
        return 5, "Verify identity", "Possible staff name match. Confirm identity before outreach."
    if row.restricted:
        return 4, "Contact restriction", "Review restrictions. Do not initiate outreach."
    if row.unread:
        return 0, "Unread file email", "Read the email before following up."
    if row.due and _utc(row.due) <= _utc(now):
        return 0, "Response overdue", "Check ownership and the response history now."
    if row.reply and (not row.connected or _utc(row.reply) > _utc(row.connected)):
        return 1, "Incoming message", "Check whether the client still needs a reply."
    if row.unclaimed:
        return 1, "Unclaimed", "Assign the response and check contact permission."
    if row.submitted or row.path.startswith("/pipeline?review="):
        return 2, "Ready for review", "Review the application and record the next step."
    if row.incomplete:
        return 2, "Incomplete", "Check what’s missing and confirm permission before follow-up."
    if row.path.startswith("/clients/"):
        return 2, "Contact request", "Check the request and verify the contact method."
    if row.connected or row.attempted:
        return 3, "Follow-up", "Check the last staff update and record the next step."
    return 2, "Needs review", "Check prior messages and contact permission."


def _history(row: LeadRow) -> str:
    items = []
    if row.unread:
        items.append(f"Unread file emails · {row.unread}")
    if row.reply:
        items.append("Inbound recorded " + local_stamp(row.reply))
    if row.connected:
        items.append("Staff connection " + local_stamp(row.connected))
    elif row.attempted:
        items.append("Staff attempt " + local_stamp(row.attempted))
    else:
        items.append("No staff contact confirmed here")
    if row.staff_delivery:
        items.append("Staff email delivered " + local_stamp(row.staff_delivery))
    if row.automated:
        items.append("Automated delivery " + local_stamp(row.automated))
    return " · ".join(items)


def _priority_rows(rows, now):
    # Identical names alone never merge files. Multiple requests for the same
    # client are one action, retaining the most recent request.
    unique = {}
    for row in sorted(rows, key=lambda r: r.when, reverse=True):
        if _staff_path(row.path):
            unique.setdefault(row.path, row)
    internal = {r.name.casefold() for r in unique.values() if r.internal and r.name}
    for path, row in unique.items():
        if row.name and row.name.casefold() in internal:
            unique[path] = replace(row, verify_identity=True)
    return sorted(unique.values(), key=lambda r: (_action(r, now)[0], r.when))


async def older_pending(db, *, owner_id: UUID, start: datetime) -> int | None:
    """Live backlog context only for the existing primary reminder recipient."""
    from app.services import connection_activity, working_capital_alerts

    _, primary = await connection_activity.alert_recipients(db)
    if (
        not primary
        or primary.id != owner_id
        or not get_settings().working_capital_daily_reminders_enabled
    ):
        return None
    reviews = working_capital_alerts._pending().where(Review.created_at < start)
    playbooks = working_capital_alerts._pending_playbooks().where(Intake.created_at < start)
    files = (
        reviews.with_only_columns(Intake.id, maintain_column_froms=True)
        .union(playbooks.with_only_columns(Intake.id, maintain_column_froms=True))
        .subquery()
    )
    return await db.scalar(select(func.count()).select_from(files))


def render(
    rows: list[LeadRow],
    base: str,
    total: int,
    *,
    pending: bool = False,
    now: datetime,
    older: int | None = None,
) -> tuple[str, str]:
    """Build the final recipient's action list. No credentials or tracking redirects."""
    if base != STAFF_ORIGIN:
        return "", ""
    ordered = _priority_rows(rows, now)
    no_new = not pending and not total and all(row.earlier for row in rows)
    heading = "Needs your attention"
    empty = "No new leads or submissions in this reporting window."
    scope = "Unread checks cover only email linked to your QC files. Texts, WhatsApp and other inboxes aren’t checked."
    backlog = ""
    backlog_text = ""
    if older:
        url = base + "/pipeline?attention=pending"
        label = f"{older} older pending " + ("file" if older == 1 else "files")
        backlog = (
            f'<p style="font:bold 15px/22px Arial,sans-serif"><a ses:no-track href="{url}" '
            f'style="color:#00685f">{label} · Review pipeline</a></p>'
        )
        backlog_text = f"\n{label} · Review pipeline\n{url}"
    if not ordered:
        message = (
            empty
            if no_new
            else "Open the dashboard to review this activity. Individual details are unavailable."
        )
        return (
            design.section(heading) + backlog + design.note(message) + design.note(scope),
            f"{heading}{backlog_text}\n{message}\n{scope}",
        )

    visible = ordered[:_LIMIT]
    counts = [_action(r, now)[0] for r in visible]
    summary = (
        f"{sum(n < 4 for n in counts)} to review  ·  {counts.count(5)} to verify  ·  "
        f"{counts.count(6)} internal/test"
    )
    if 4 in counts:
        summary += f"  ·  {counts.count(4)} restricted"
    if len(rows) > _LIMIT or (pending and total > len(visible)):
        summary = f"First {len(visible)} shown · " + summary + ". See the dashboard for the rest."
    if no_new:
        summary += ". " + empty
    caption = (
        "Playbook times are signup times. Check permissions before outreach."
        if pending
        else "One action per file or contact. Unread email on earlier files is separate from new leads."
    )
    text = [heading, summary + backlog_text, caption]
    html = [design.section(heading), design.paragraph(summary), backlog, design.note(caption)]
    for row in visible:
        priority, status, action = _action(row, now)
        color = "#945012" if priority >= 4 else "#9d3232" if priority < 2 else "#00685f"
        destination = base + row.path
        label = "Open contact" if row.path.startswith("/clients/") else "Open file"
        names = list(
            dict.fromkeys(
                n for n in (clean_name(row.business), clean_name(row.name, person=True)) if n
            )
        )
        name = " · ".join(names) or "Name unavailable"
        when = local_stamp(row.when, fmt="%b %-d, %Y · %-I:%M %p") + " · " + _age(row.when, now)
        event = ("Earlier file · " if row.earlier else "") + row.event
        channel = row.channel or "Channel unknown"
        page = public_page(row.page)
        url = "https://qualifiedcommercial.com" + page if page else None
        history = _history(row)
        text.extend(
            ["", status.upper(), name, event, when, history, channel, url or "Page not recorded"]
        )
        if row.note:
            text.append(row.note)
        text.extend([action, label + "  " + destination])
        link = (
            (
                f'<a ses:no-track href="{escape(url)}" style="color:#00685f;word-break:break-all">'
                f"{escape(page)}</a>"
            )
            if url
            else "Page not recorded"
        )
        note = f'<div style="color:#774913">{escape(row.note)}</div>' if row.note else ""
        html.append(
            '<table role="presentation" width="100%" cellspacing="0" cellpadding="0" '
            'style="table-layout:fixed;border-collapse:collapse;margin:0 0 14px"><tr>'
            f'<td bgcolor="#f5f8fa" style="border-left:4px solid {color};padding:14px;'
            'font:14px/21px Arial,sans-serif;color:#294456;overflow-wrap:anywhere;word-wrap:break-word">'
            f'<strong style="color:{color}">{escape(status.upper())}</strong>'
            f'<div style="margin:4px 0;font:bold 18px/23px Arial,sans-serif;color:#102b43">{escape(name)}</div>'
            f"{escape(event)}<br>{escape(when)}"
            f'<div style="margin:8px 0">{escape(history)}</div>{escape(channel)} · {link}{note}'
            f'<div style="font-weight:bold;margin:10px 0">{escape(action)}</div>'
            f'<a ses:no-track href="{escape(destination)}" style="display:inline-block;'
            "padding:12px 19px;background:#00685f;color:#ffffff;border-radius:6px;text-decoration:none;"
            f'font-weight:bold">{label}</a></td></tr></table>'
        )
    return "".join(html) + design.note(scope), "\n".join([*text, scope])
