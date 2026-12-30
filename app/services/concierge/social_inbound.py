"""One authorized incoming turn. No polling, contact imports or stored chat bodies.

Only a keyed receipt and local intent survive the request. The destination
exists in memory until the post-commit job finishes. A lost job goes to staff,
never to another transport or an automatic retry.
"""

import hmac
import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from sqlalchemy import delete, select
from sqlalchemy.dialects.postgresql import insert

from app.config import get_settings
from app.db import SessionLocal
from app.models.concierge import (
    Conversation,
    Event,
    SocialPairing,
    SocialPrincipal,
    SocialReceipt,
)
from app.services.ai import concierge_progress as program
from app.services.concierge import (
    claude_api,
    claude_budget,
    claude_identity,
    lead_guidance,
    response,
    scoped_mcp,
    social_alerts,
    social_guidance,
    social_hold,
    social_hours,
    social_link,
    social_provider,
    social_scope,
    state,
)
from app.services.sms.optout import record_opt_out

_META = ("messenger", "instagram")
_ID = re.compile(r"[1-9][0-9]{0,19}")
_OPEN = ("queued", "ranking", "sending")
_REQUESTS = ("status", "resume", "next")


@dataclass(frozen=True, repr=False)
class Route:
    channel: str
    asset: str
    key: bytes
    secret: bytes
    own_app: str
    page: str
    token: str
    mode: str

    def identity(self, actor):
        return hmac.digest(
            self.key, f"sender:{self.channel}:{self.asset}:{actor}".encode(), "sha256"
        ).hex()


def route(channel):
    cfg = get_settings()
    if not cfg.concierge_social_enabled or channel not in (*_META, "whatsapp"):
        return None
    key = cfg.concierge_social_key.get_secret_value().encode()
    mode = getattr(cfg, "concierge_social_" + channel)
    if mode not in ("review", "live") or len(key) < 32:
        return None
    if channel == "whatsapp":
        # YCloud can only route consented inbound support to staff. No sending.
        if mode != "review":
            return None
        asset = cfg.concierge_social_waba_id
        secret = cfg.concierge_social_ycloud_secret.get_secret_value().encode()
        page = app = token = ""
    else:
        app, page = cfg.concierge_social_meta_app_id, cfg.concierge_social_page_id
        if not _ID.fullmatch(app) or not _ID.fullmatch(page):
            return None
        asset = cfg.concierge_social_instagram_id if channel == "instagram" else page
        if channel == "instagram" and asset == page:
            return None
        secret = cfg.concierge_social_meta_secret.get_secret_value().encode()
        token = cfg.concierge_social_page_token.get_secret_value()
    if not _ID.fullmatch(asset) or len(secret) < 16 or secret == key:
        return None
    return Route(channel, asset, key, secret, app, page, token, mode)


def cleared(channel, now, occurred=None):
    """Each owned native channel needs its own current account-status check."""
    if channel not in _META:
        return False
    cfg = get_settings()
    checked = getattr(cfg, f"concierge_social_{channel}_checked_at", None)
    end = getattr(cfg, f"concierge_social_{channel}_cleared_until", None)
    return bool(
        social_scope.audience(route(channel)) is not None
        and isinstance(checked, datetime)
        and checked.utcoffset() is not None
        and isinstance(end, datetime)
        and end.utcoffset() is not None
        and checked <= now
        and (occurred is None or checked <= occurred <= now)
        and now + timedelta(seconds=8) < end <= checked + timedelta(hours=24)
    )


def discovery_enabled(dest):
    cfg = get_settings()
    if not (cfg.concierge_social_discovery and cfg.concierge_social_dialogue):
        return False
    audience = social_scope.audience(dest)
    return bool(
        dest and dest.channel in _META and dest.mode == "live" and audience and not audience.sender
    )


async def _can_answer(db, dest, signal, now):
    cfg = get_settings()
    deadline = cfg.concierge_social_verified_until
    audience = social_scope.audience(dest)
    return bool(
        response.enabled()
        and dest
        and audience
        and audience.permits_sender(dest.identity(signal.actor))
        and audience.permits_question(signal)
        and dest.mode == "live"
        and dest.channel in _META
        and signal.channel == dest.channel
        and signal.intent in (*_REQUESTS, *social_guidance.conversation_topics())
        and (
            signal.intent in (*_REQUESTS, *social_guidance.PUBLIC_INTENTS)
            or discovery_enabled(dest)
        )
        and cleared(dest.channel, now, signal.occurred)
        and dest.token
        and not cfg.concierge_automation
        and not cfg.concierge_bedrock
        and deadline
        and deadline.tzinfo
        and now + timedelta(seconds=8) < deadline
        and signal.occurred <= now < signal.occurred + state.SLA - timedelta(seconds=8)
        and await social_hours.permits(db, signal, now)
        and not await social_hold.blocked(db, dest.channel)
    )


async def _sender(db, dest, signal):
    key = dest.identity(signal.actor)
    if db.get_bind().dialect.name == "postgresql":
        await db.execute(
            insert(SocialPrincipal)
            .values(key=key, channel=signal.channel)
            .on_conflict_do_nothing(index_elements=["key"])
        )
    principal = await db.get(SocialPrincipal, key, with_for_update=True, populate_existing=True)
    if not principal:
        principal = SocialPrincipal(key=key, channel=signal.channel)
        db.add(principal)
        await db.flush()
    return principal


async def _linked(db, principal):
    if not principal.intake_id:
        return None
    draft = await db.scalar(
        select(state.Draft).where(state.Draft.intake_id == principal.intake_id).with_for_update()
    )
    if not draft:
        return None
    await state.lock_recipient(db, draft.phone)
    return await state.file_for(db, principal.intake_id, lock=True)


async def _whatsapp(db, signal, now):
    # Never infer a WhatsApp binding from a profile, Page or mapped social ID.
    await state.lock_recipient(db, signal.actor)
    candidates = (
        await db.execute(
            state.files()
            .where(
                Conversation.recipient_key == state.key(signal.actor),
                Conversation.whatsapp.is_(True),
                state.Draft.sms_verified_at <= signal.occurred,
                state.Draft.expires_at > now,
                state.Draft.submitted_at.is_(None),
            )
            .limit(2)
            .with_for_update(of=Conversation)
        )
    ).all()
    if len(candidates) != 1:
        return None
    row, draft, intake = candidates[0]
    last = await db.scalar(
        select(Event)
        .where(Event.intake_id == row.intake_id, Event.kind == "preferences")
        .order_by(Event.at.desc())
        .limit(1)
    )
    if (
        not last
        or not last.whatsapp
        or last.disclosure != state.DISCLOSURE
        or state.utc(last.at) >= signal.occurred
        or intake.delete_requested_at
        or intake.completed_at
        or await state.blocked(db, row, draft, intake)
    ):
        return None
    return row, draft, intake


async def _notice(db, receipt):
    # Alert without exposing the sender, the message, or a link to a guessed file.
    recent = await db.scalar(
        select(SocialReceipt.reference)
        .where(
            SocialReceipt.principal_key == receipt.principal_key,
            SocialReceipt.state.in_(("review", "unknown", "failed")),
            SocialReceipt.reference != receipt.reference,
            SocialReceipt.received_at >= receipt.received_at - timedelta(minutes=2),
        )
        .limit(1)
    )
    if not recent and not await social_alerts.notify(db, receipt.channel):
        # A missing owner/preference must not suppress later alerts.
        if receipt.state == "review":
            receipt.state = "unrouted"


@dataclass(frozen=True, repr=False, slots=True)
class PublicTurn:
    previous: str


@dataclass(frozen=True, repr=False, slots=True)
class Composed:
    route: Route
    context: PublicTurn
    line: str


def _dialogue(signal, principal):
    return (
        get_settings().concierge_social_dialogue
        and signal.channel in _META
        and signal.intent in social_guidance.conversation_topics()
        and not principal.intake_id
        and not principal.linked_at
    )


async def _public_turn(db, receipt):
    # Read topic codes only. A handoff, ambiguous outcome, or simultaneous
    # request prevents automation from interrupting staff. Never replay a link.
    previous = (
        await db.execute(
            select(SocialReceipt.intent, SocialReceipt.state, SocialReceipt.updated_at)
            .where(
                SocialReceipt.principal_key == receipt.principal_key,
                SocialReceipt.reference != receipt.reference,
                SocialReceipt.state.in_(
                    ("review", "unrouted", "accepted", "failed", "unknown", *_OPEN)
                ),
                SocialReceipt.received_at >= receipt.received_at - timedelta(hours=24),
            )
            .order_by(SocialReceipt.updated_at.desc())
            .limit(8)
        )
    ).all()
    if not previous:
        return PublicTurn("")
    audience = social_scope.audience(route(receipt.channel))
    if (
        not get_settings().concierge_social_dialogue
        or not audience
        or audience.sender
        or receipt.intent == "greeting"
        or len(previous) >= min(8, len(social_guidance.conversation_topics()))
        or any(
            outcome != "accepted"
            or topic not in social_guidance.conversation_topics()
            or topic == receipt.intent
            or state.utc(at) >= state.utc(receipt.occurred)
            for topic, outcome, at in previous
        )
    ):
        return None
    return PublicTurn(previous[0][0])


async def _bound_file(db, principal):
    """Verify a current binding even when automation has already been paused."""
    if not principal.linked_at or not (linked := await _linked(db, principal)):
        return None
    row, draft, intake = linked
    link = await db.get(SocialPairing, (row.intake_id, principal.channel))
    if (
        link
        and link.used_at
        and not link.revoked_at
        and state.utc(link.used_at) == state.utc(principal.linked_at)
        and link.binding == social_link._binding(row, draft, intake, link, principal.key)
    ):
        return linked
    return None


async def _stop(db, principal, signal):
    principal.paused = principal.suppressed = True
    if signal.channel == "whatsapp":
        await state.lock_recipient(db, signal.actor)
        await record_opt_out(db, phone_e164=signal.actor, source="whatsapp_reply")
    elif principal.intake_id:
        if linked := await _bound_file(db, principal):
            await record_opt_out(
                db, phone_e164=state.canonical_phone(linked[1].phone), source="social_reply"
            )


async def _file_turn(db, principal, signal, receipt, linked, eligible, now):
    row, draft, intake = linked
    receipt.intake_id = intake.id
    allowed = eligible and signal.intent in _REQUESTS
    if allowed:
        link = await db.get(SocialPairing, (intake.id, signal.channel))
        row.locale = link.locale
    await state.cancel(db, row)
    started = min(now, signal.occurred)
    row.started_at = row.started_at or started
    row.idle_at = None
    row.reply_at, row.intent = now, signal.intent
    row.due_at = row.due_at or await state.deadline(db, started)
    if signal.intent == "callback":
        row.callback_requested = True
    if not allowed:
        row.handoff = True
    row.status = "pending" if allowed else "paused"
    event = state.record(db, row, "inbound", now, dedupe=receipt.reference)
    # No next_at means the normal SMS worker cannot reserve this event.
    event.channel = signal.channel
    event.state = "pending" if allowed else "recorded"
    lead = await response.ingest(
        db,
        intake,
        kind="inbound",
        reference=receipt.reference,
        now=started,
        conversation=row,
    )
    if not allowed:
        return
    if (
        not lead
        or lead.owner_id
        or lead.submitted_at
        or lead.attempted_at
        or response.satisfied(lead)
    ):
        row.status, row.handoff, event.state = "paused", True, "cancelled"
        return
    lead.assistant_event_id = event.id
    if not lead.assistant_eligible_at:
        lead.assistant_eligible_at = started
        response._record(db, lead, "assistant_eligible", started)
    lead.mode, lead.assistant_status = "assistant", "pending"
    receipt.state = "queued"


async def receive(db, dest, signal, now):
    if signal.channel != dest.channel:
        return False
    audience = social_scope.audience(dest)
    if signal.channel in _META and signal.intent not in ("stop", "takeover"):
        if (
            not audience
            or not audience.permits_sender(dest.identity(signal.actor))
            or not audience.permits_question(signal)
        ):
            return False
    principal = await _sender(db, dest, signal)
    if await db.get(SocialReceipt, signal.reference):
        return False
    receipt = SocialReceipt(
        reference=signal.reference,
        principal_key=principal.key,
        channel=signal.channel,
        received_at=now,
        updated_at=now,
        occurred=signal.occurred,
        intent=signal.intent,
        state="ignored",
    )
    db.add(receipt)
    await db.flush()
    if signal.intent == "stop":
        await _stop(db, principal, signal)
        receipt.state = "suppressed"
        return False
    if principal.suppressed or not response.enabled():
        return False
    if signal.intent == "pair":
        if signal.channel in _META and await social_link.pair(
            db,
            principal=principal,
            channel=signal.channel,
            pair=signal.pair,
            occurred=signal.occurred,
            now=now,
        ):
            receipt.state, receipt.intake_id = "paired", principal.intake_id
        return False
    if signal.intent == "takeover":
        principal.paused = True
        receipt.state = "takeover"
        if (
            principal.intake_id
            and principal.linked_at
            and state.utc(principal.linked_at) < signal.occurred
            and (linked := await _bound_file(db, principal))
        ):
            row = linked[0]
            await state.cancel(db, row)
            row.handoff, row.status = True, "paused"
            state.record(db, row, "handoff", now)
            await response.pause(db, row, now)
        return False
    if principal.paused:
        return False
    # Check the binding before fetching even the first draft or file row.
    # Opt-outs and staff pauses above keep their independent authority.
    if (
        principal.intake_id
        and signal.channel in _META
        and (not audience or not audience.permits_file(dest, principal.intake_id))
    ):
        return False
    receipt.state = "review"
    # An explicit request for staff to call never authorizes a reply.
    callback = signal.intent == "callback"
    eligible = (
        not callback
        and (
            not principal.last_reply_at
            or state.utc(principal.last_reply_at) + timedelta(seconds=20) <= now
            or _dialogue(signal, principal)
        )
        and await _can_answer(db, dest, signal, now)
    )
    if signal.channel == "whatsapp":
        linked = await _whatsapp(db, signal, now)
    elif principal.intake_id:
        linked = await _linked(db, principal)
        verify = social_link.verified_request if callback else social_link.active
        if not (
            linked
            and principal.channel == signal.channel
            and principal.linked_at
            and state.utc(principal.linked_at) < signal.occurred
            and await verify(db, principal, *linked, now)
        ):
            linked = None
    else:
        linked = None
    if linked:

        async def execute():
            await _file_turn(db, principal, signal, receipt, linked, eligible, now)

        await scoped_mcp.incoming(signal.intent, execute)
    elif (
        eligible
        and get_settings().concierge_social_apply
        and signal.intent in social_guidance.conversation_topics()
        and not principal.intake_id
        and not principal.linked_at
        and await _public_turn(db, receipt)
    ):
        # Every turn requires a separate inbound request. No file lookup,
        # background follow-up or enrollment in reminders.
        receipt.state = "queued"
        receipt.action = "dialogue" if get_settings().concierge_social_dialogue else receipt.intent
    else:
        await _notice(db, receipt)
    return receipt.state == "queued"


def _now():
    return datetime.now(UTC)


def _model_ready(now):
    cfg = get_settings()
    start, end = cfg.concierge_claude_start_at, cfg.concierge_claude_expires_at
    return bool(
        cfg.concierge_social_claude
        and start
        and start.tzinfo
        and end
        and end.tzinfo
        and start <= now
        and now + timedelta(seconds=15) < end
        and claude_identity.configured(cfg)
    )


async def _finish(db, p, r, status, now):
    r.state, r.updated_at = status, now
    if not r.intake_id:
        if (
            status not in ("accepted", "restricted", "limited")
            and not p.suppressed
            and not p.paused
        ):
            if status in ("failed", "unknown"):
                p.paused = True
            await _notice(db, r)
        return
    row = await db.get(Conversation, r.intake_id, with_for_update=True, populate_existing=True)
    event = await db.scalar(
        select(Event)
        .where(Event.intake_id == r.intake_id, Event.dedupe == r.reference)
        .with_for_update()
    )
    if not event or event.state not in ("pending", "reserved"):
        return
    if status in ("unknown", "failed", "review"):
        p.paused = True
    event.state, event.provider = status, "meta"
    if status == "accepted":
        event.answered_at = now
    changed = await response.transition(
        db, event, "accepted" if status == "accepted" else "failed", now
    )
    if changed and row and row.status == "pending" and not row.handoff:
        if status == "accepted":
            row.accepted_at, row.due_at, row.status = now, None, "accepted"
        else:
            row.handoff, row.status = True, "review"
        state.record(db, row, "social_" + status, now).channel = r.channel


async def _current(db, signal, expected):
    """Reacquire the same authenticated contact and the exact original turn."""
    dest = route(signal.channel)
    if not dest:
        return None
    p = await db.get(SocialPrincipal, dest.identity(signal.actor), with_for_update=True)
    r = await db.get(SocialReceipt, signal.reference, with_for_update=True)
    if not p or not r or r.state != expected or r.principal_key != p.key:
        return None
    now = _now()
    audience = social_scope.audience(dest)
    if (
        p.suppressed
        or p.paused
        or p.intake_id != r.intake_id
        or not audience
        or (r.intake_id and not audience.permits_file(dest, r.intake_id))
        or p.channel != signal.channel
        or signal.intent != r.intent
        or state.utc(r.occurred) != signal.occurred
        or not await _can_answer(db, dest, signal, now)
        or (
            p.last_reply_at
            and state.utc(p.last_reply_at) > now - timedelta(seconds=20)
            and not _dialogue(signal, p)
        )
    ):
        await _finish(db, p, r, "blocked", now)
        return None
    if not r.intake_id:
        if (
            not p.linked_at
            and r.intent in social_guidance.conversation_topics()
            and get_settings().concierge_social_apply
            and (r.action == "dialogue") == get_settings().concierge_social_dialogue
            and (public := await _public_turn(db, r))
        ):
            if get_settings().concierge_social_dialogue:
                if not _model_ready(now):
                    await _finish(db, p, r, "review", now)
                    return None
                return dest, p, r, None, public, signal.locale
            return dest, p, r, None, None, signal.locale
        await _finish(db, p, r, "review", now)
        return None
    linked = await _linked(db, p)
    if linked and await social_link.active(db, p, *linked, now) and _model_ready(now):
        row, draft, intake = linked
        event = await db.scalar(
            select(Event)
            .where(Event.intake_id == r.intake_id, Event.dedupe == r.reference)
            .with_for_update()
        )
        lead = await response._lock(db, r.intake_id)
        if (
            row.status == "pending"
            and row.intent == r.intent
            and r.intent in _REQUESTS
            and event
            and event.channel == signal.channel
            and event.state == "pending"
            and lead
            and not lead.owner_id
            and not lead.attempted_at
            and not lead.submitted_at
            and not response.satisfied(lead)
            and lead.mode == "assistant"
            and lead.assistant_event_id == event.id
            and lead.assistant_status == "pending"
        ):
            progress = await program.project(db, draft, intake, inactive=row.inactive)
            if claude_api._request(progress, event.locale, r.intent, social=True) is not None:
                return dest, p, r, event, progress, event.locale
    await _finish(db, p, r, "review", now)
    return None


async def _rank(progress, locale, intent, *, recheck=None):
    cfg = get_settings()
    target = claude_identity.target(cfg)
    if not target or not recheck:
        return claude_api.Decision("", 0, "fallback")
    auth = await claude_identity.acquire(cfg)
    if isinstance(auth, claude_api.Decision):
        return auth
    if not await recheck() or target != claude_identity.target(get_settings()):
        return claude_api.Decision("", 0, "fallback")
    if isinstance(progress, PublicTurn):
        return await claude_api.public_reply(locale, intent, progress.previous, bearer=auth)
    return await claude_api.choose(progress, locale, intent, bearer=auth, social=True)


async def _reserve(signal):
    async with SessionLocal() as db, db.begin():
        turn = await _current(db, signal, "queued")
        if not turn:
            return False
        dest, p, r, event, progress, locale = turn
        if event is None and progress is None:
            r.action, r.state, r.updated_at = r.intent, "sending", _now()
            return True
        now = _now()
        if not await claude_budget.reserve(db, now):
            await _finish(db, p, r, "review", now)
            return False
        r.state, r.updated_at = "ranking", now
        binding = (p.key, r.intake_id, event.id if event else None)

    async def recheck():
        # The identity exchange can outlive consent, the SLA or a staff claim.
        # Reacquire the original turn, then release locks before any model I/O.
        async with SessionLocal() as check, check.begin():
            current = await _current(check, signal, "ranking")
            if not current:
                return False
            route_now, sender, receipt, pending, fresh, language = current
            budget = await claude_budget.health(check, _now())
            return (
                route_now == dest
                and (sender.key, receipt.intake_id, pending.id if pending else None) == binding
                and progress == fresh
                and locale == language
                and budget["state"] in ("ready", "busy")
                and budget["held_micros"] >= claude_api.RESERVE_MICROS
            )

    # Commit the unique receipt and the provider budget hold before inference.
    # Unknown costs remain reserved if a process exits before settlement.
    if get_settings().concierge_claude_wif_enabled:
        decision = await _rank(progress, locale, signal.intent, recheck=recheck)
    else:
        decision = await _rank(progress, locale, signal.intent)
    async with SessionLocal() as db, db.begin():
        await claude_budget.settle(db, _now(), decision.cost_micros, decision.status)
    async with SessionLocal() as db, db.begin():
        turn = await _current(db, signal, "ranking")
        if not turn:
            return False
        current_route, p, r, event, fresh, language = turn
        if (
            decision.status == "ok"
            and progress == fresh
            and locale == language
            and current_route == dest
        ):
            if isinstance(fresh, PublicTurn):
                from app.services.concierge import social_dialogue

                if social_dialogue.render(
                    r.intent, language, decision.text, returning=bool(fresh.previous)
                ):
                    r.state, r.updated_at = "sending", _now()
                    return Composed(dest, fresh, decision.text)
                await _finish(db, p, r, "review", _now())
                return False
            for action in lead_guidance.options(fresh, signal.intent):
                if decision.text == lead_guidance.render(language, action):
                    r.action, r.state, r.updated_at = action, "sending", _now()
                    return True
        await _finish(db, p, r, "review", _now())
        return False


async def dispatch(signal):
    try:
        prepared = await _reserve(signal)
        if not prepared:
            return
        async with SessionLocal() as db, db.begin():
            turn = await _current(db, signal, "sending")
            if not turn:
                return
            dest, p, r, event, progress, locale = turn
            # Serialize final sends per owned channel, including across workers.
            # A competing channel hold must commit before another attempt.
            if await social_hold.blocked(db, signal.channel, lock=True) or not await _can_answer(
                db, dest, signal, _now()
            ):
                await _finish(db, p, r, "blocked", _now())
                return
            if event is not None:
                if r.action not in lead_guidance.options(
                    progress, signal.intent
                ) or not await response.transition(db, event, "attempted", _now()):
                    await _finish(db, p, r, "review", _now())
                    return
                text = social_guidance.render_step(locale, r.action)
            elif isinstance(prepared, Composed) or isinstance(progress, PublicTurn):
                from app.services.concierge import social_dialogue

                if (
                    not isinstance(prepared, Composed)
                    or prepared.context != progress
                    or dest != prepared.route
                ):
                    await _finish(db, p, r, "blocked", _now())
                    return
                text = social_dialogue.render(
                    r.intent, locale, prepared.line, returning=bool(progress.previous)
                )
            else:
                text = social_guidance.render_public(signal.intent, locale)
            if not text:
                await _finish(db, p, r, "review", _now())
                return
            result = "unknown"

            async def send():
                nonlocal result
                # Hold the sender and file locks across the single bounded call.
                # The durable sending state prevents redelivery on a lost response.
                result = await social_provider.reply(
                    permit=social_provider.Permit(
                        channel=signal.channel,
                        received_at=signal.occurred,
                        origin="inbound_message",
                        native_approved=cleared(signal.channel, _now(), signal.occurred),
                        restricted=False,
                        staff_owned=p.paused,
                    ),
                    channel=signal.channel,
                    actor=signal.actor,
                    asset=dest.page,
                    credential=dest.token,
                    text=text,
                    reference=r.reference,
                    window_open=_now() < signal.occurred + state.SLA,
                    free=True,
                )

            if event is not None:
                await scoped_mcp.invoke("send_step", send, progress=progress, locale=locale)
            else:
                await send()
            p.last_reply_at = _now()
            if result in ("restricted", "limited"):
                await social_hold.hold(db, signal.channel, result, _now())
                # Preserve the provider hold even if downstream lead accounting
                # fails. Recovery reviews an interrupted receipt without retry.
                try:
                    async with db.begin_nested():
                        await _finish(db, p, r, result, _now())
                except Exception:
                    pass
                return
            if result not in ("accepted", "failed", "blocked"):
                result = "unknown"
            await _finish(db, p, r, result, _now())
    except Exception:
        # Never log exception strings containing transient identifiers. The
        # sweeper routes interrupted jobs to review without another send.
        return


async def recover():
    """Bounded recovery without replaying destinations or awaiting provider I/O."""
    if not get_settings().concierge_social_enabled:
        return
    now = _now()
    async with SessionLocal() as db, db.begin():
        work = (
            await db.execute(
                select(SocialReceipt.reference, SocialReceipt.principal_key)
                .where(
                    SocialReceipt.state.in_(_OPEN),
                    SocialReceipt.updated_at < now - timedelta(seconds=40),
                )
                .order_by(SocialReceipt.received_at)
                .limit(16)
            )
        ).all()
    for ref, key in work:
        async with SessionLocal() as db, db.begin():
            p = await db.scalar(
                select(SocialPrincipal)
                .where(SocialPrincipal.key == key)
                .with_for_update(skip_locked=True)
            )
            if not p:
                continue
            r = await db.get(SocialReceipt, ref, with_for_update=True, populate_existing=True)
            if r and r.state in _OPEN and state.utc(r.updated_at) < now - timedelta(seconds=40):
                await _finish(db, p, r, "unknown" if r.state == "sending" else "review", now)
    # Social ranking has its own switch. The draft worker can be off while
    # this service still needs opening-balance, expiry and pending owner bells.
    if get_settings().concierge_social_claude:
        async with SessionLocal() as db, db.begin():
            await claude_budget.maintain(db, now)
    async with SessionLocal() as db, db.begin():
        old = (
            select(SocialReceipt.reference)
            .where(
                SocialReceipt.received_at < now - timedelta(days=30),
                SocialReceipt.state.not_in(_OPEN),
            )
            .limit(50)
        )
        await db.execute(delete(SocialReceipt).where(SocialReceipt.reference.in_(old)))
        # Suppression, operator holds and verified grants must survive retention.
        unused = (
            select(SocialPrincipal.key)
            .where(
                SocialPrincipal.intake_id.is_(None),
                SocialPrincipal.linked_at.is_(None),
                SocialPrincipal.suppressed.is_(False),
                SocialPrincipal.paused.is_(False),
                ~select(SocialReceipt.reference)
                .where(SocialReceipt.principal_key == SocialPrincipal.key)
                .exists(),
            )
            .limit(50)
            .with_for_update(skip_locked=True)
        )
        await db.execute(delete(SocialPrincipal).where(SocialPrincipal.key.in_(unused)))
