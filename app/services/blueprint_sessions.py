"""One saved blueprint, one real file, one evidence room; no application submission."""
from __future__ import annotations

import hashlib
import hmac
import json
import secrets
from datetime import UTC, datetime, timedelta
from uuid import NAMESPACE_URL, UUID, uuid5

from fastapi import BackgroundTasks, HTTPException
from sqlalchemy import func, select, text

from app.enums import Role
from app.models.activity import Activity
from app.models.application_profile import ApplicationProfile, ApplicationProgramSelection
from app.models.bucket import Bucket, BucketRequestedDocument, BucketUploadLink
from app.models.client import Client
from app.models.public_underwriting_intake import PublicUnderwritingIntake
from app.services import blueprint_verification, resource_assessments, working_capital_alerts
from app.services.pilot_campaign_attribution import (
    AD_KEYS,
    file_campaign,
    safe_ad_metadata,
    safe_pilot_tags,
)

_STARTS: dict[str, float] = {}
_RESUMES: dict[str, float] = {}
TOKEN_DAYS = 14


def blueprint_data(intake):
    return (getattr(intake, "intake_state", None) or {}).get("blueprint") or {}


def is_blueprint(intake):
    return (getattr(intake, "intake_state", None) or {}).get("experience_mode") == "blueprint"


def token_for(intake, *, nonce=None):
    nonce = blueprint_data(intake).get("token_nonce", "") if nonce is None else nonce
    message = f"blueprint:{intake.id.hex}:{nonce}"
    signature = hmac.new(resource_assessments._secret(), message.encode(), hashlib.sha256).hexdigest()
    return intake.id.hex + "." + signature


def _signup_attribution(values):
    attribution = resource_assessments.safe_attribution(values)
    if attribution.get("utm_campaign") != "underwriting_secrets":
        return attribution
    # Validate original strings before generic resource normalization can turn
    # a padded label into a match. Keep the ordinary first-party page context.
    context = {key: attribution[key] for key in ("source", "page", "campaign", "cta") if key in attribution}
    labels = safe_pilot_tags(values, campaign="underwriting_secrets")
    if not labels:
        return context
    return {**context, **file_campaign({**labels, **safe_ad_metadata(values, "meta")})}


def _stamp(payload):
    record = payload.model_dump(mode="json")
    # Old clients omitted this field and always requested delivery. Keep their retry stamp valid.
    if record.get("email_delivery_requested") is True:
        record.pop("email_delivery_requested")
    # An optional URL hint may be missing on retry. It never replaces the
    # original attribution or changes contact and consent conflict checks.
    if isinstance(record.get("attribution"), dict):
        record["attribution"] = {k: v for k, v in record["attribution"].items() if k not in AD_KEYS}
    return hashlib.sha256(json.dumps(record, sort_keys=True).encode()).hexdigest()


def _reject_revision(data, expected):
    if data.get("revision", 1) != expected:
        raise HTTPException(409, {"code": "blueprint_revision_conflict",
                                  "message": "Your blueprint changed. Reload it before saving.",
                                  "current_revision": data.get("revision", 1)})


def state_for(intake, profile, link, token=None):
    from app.dealer_os.services import client_room
    data = blueprint_data(intake)
    result = {"intake_id": str(intake.id), "profile_id": str(profile.id),
              "bucket_id": str(intake.bucket_id), "revision": data.get("revision", 1),
              "lifecycle": profile.underwriting_status, "variant": intake.variant,
              "mode": "blueprint" if is_blueprint(intake) else "application",
              "contact": {"name": intake.full_name, "email": intake.email,
                          "phone": intake.phone, "business_name": intake.business_name},
              "answers": data.get("answers", {}), "current_step": data.get("current_step", 1),
              "room_pin_setup_required": client_room.passcode_needs_setup(link),
              "room_url": client_room.room_url(link.token), "locale": str(intake.preferred_language or "en")}
    if blueprint_verification.mobile(intake):
        result["verification"] = blueprint_verification.public_state(intake)
        if not result["verification"]["sms_verified"] or result["room_pin_setup_required"]:
            result["room_url"] = None
    if token is not None:
        result["blueprint_token"] = token
    return result


async def authorize(db, token: str, *, lock: bool = False):
    try:
        intake_id = UUID(hex=token.split(".", 1)[0])
    except (ValueError, AttributeError):
        raise HTTPException(404, "Blueprint access is invalid or expired.") from None
    stmt = select(PublicUnderwritingIntake).where(PublicUnderwritingIntake.id == intake_id)
    if lock:
        stmt = stmt.with_for_update().execution_options(populate_existing=True)
    intake = (await db.execute(stmt)).scalar_one_or_none()
    data = blueprint_data(intake) if intake else {}
    try:
        expires = datetime.fromisoformat(data["token_expires_at"])
    except (KeyError, ValueError, TypeError):
        expires = datetime.min.replace(tzinfo=UTC)
    active_valid = bool(intake and expires > datetime.now(UTC)
        and hmac.compare_digest(token_for(intake), token)
        and hmac.compare_digest(intake.token_hash, hashlib.sha256(token.encode()).hexdigest()))
    resume_valid = False
    if intake and data.get("resume_token_nonce"):
        try:
            resume_valid = (datetime.fromisoformat(data["resume_token_expires_at"]) > datetime.now(UTC)
                and hmac.compare_digest(token_for(intake, nonce=data["resume_token_nonce"]), token))
        except (KeyError, ValueError, TypeError):
            pass
    if (not intake or not is_blueprint(intake) or intake.archived_at is not None or not (active_valid or resume_valid)):
        raise HTTPException(404, "Blueprint access is invalid or expired.")
    profile = (await db.execute(select(ApplicationProfile).where(ApplicationProfile.intake_id == intake.id))).scalar_one_or_none()
    link = await db.get(BucketUploadLink, intake.bucket_upload_link_id)
    bucket = await db.get(Bucket, intake.bucket_id)
    from app.dealer_os.services import client_room
    if (profile is None or profile.primary_bucket_id != intake.bucket_id or bucket is None
            or bucket.archived_at is not None or link is None or link.bucket_id != intake.bucket_id
            or not client_room.link_is_usable(link)):
        raise HTTPException(404, "Blueprint room is unavailable.")
    return intake, profile, link


async def start(db, payload, request, *, background: BackgroundTasks | None = None):
    from app import request_context
    from app.dealer_os.services import client_room
    from app.routers import dealer_ai_intake as core
    from app.services import onboarding_consent
    from app.services.payment_authorization import primary_super_admin

    mobile_flow = payload.answers.get("public_flow_version") == 3
    if not mobile_flow:
        # An old page may retry a completed start. An exact existing request
        # can resume through canonical authorization, but cannot create a file.
        identifier = uuid5(NAMESPACE_URL, f"qc:blueprint:{payload.idempotency_key}")
        existing = await db.get(PublicUnderwritingIntake, identifier)
        if existing is not None:
            if blueprint_data(existing).get("start_stamp") != _stamp(payload):
                raise HTTPException(409, "Use a new request key for changed contact details.")
            token = token_for(existing)
            intake, profile, link = await authorize(db, token)
            return state_for(intake, profile, link, token)
        raise HTTPException(409, {"code": "blueprint_refresh_required", "message": "Refresh for the current playbook."})
    mobile_enabled = blueprint_verification.configuration()["enabled"]
    if mobile_flow and not mobile_enabled:
        raise HTTPException(503, "Mobile playbook access is temporarily unavailable.")
    blueprint_verification.require_waf_origin(request)
    from app.services.blueprint_forecast import BUSINESS_AGE_BANDS

    if not isinstance(payload.answers.get("business_age_band"), str) or payload.answers["business_age_band"] not in BUSINESS_AGE_BANDS:
        raise HTTPException(422, "Choose a supported business age range.")

    identifier = uuid5(NAMESPACE_URL, f"qc:blueprint:{payload.idempotency_key}")
    email = str(payload.contact.email).casefold()
    await db.execute(text("SELECT pg_advisory_xact_lock(hashtext(:key))"), {"key": f"blueprint:{identifier}"})
    await db.execute(text("SELECT pg_advisory_xact_lock(hashtext(:key))"),
                     {"key": "blueprint-email:" + hashlib.sha256(email.encode()).hexdigest()})
    existing = await db.get(PublicUnderwritingIntake, identifier)
    if existing is not None:
        if blueprint_data(existing).get("start_stamp") != _stamp(payload):
            raise HTTPException(409, "Use a new request key for changed contact details.")
        token = token_for(existing)
        intake, profile, link = await authorize(db, token)
        return state_for(intake, profile, link, token)
    if not mobile_flow:
        core._throttle_or_429(_STARTS, request_context.client_ip(request) or "unknown", 10,
                             "Please wait before starting another blueprint.")
    duplicate = (await db.execute(select(PublicUnderwritingIntake.id).where(
        func.lower(PublicUnderwritingIntake.email) == email,
        PublicUnderwritingIntake.intake_state["experience_mode"].astext == "blueprint",
        PublicUnderwritingIntake.archived_at.is_(None)))).scalar_one_or_none()
    if duplicate is not None:
        raise HTTPException(409, {"code": "blueprint_exists", "message": "Request your saved blueprint access by email."})
    client = (await db.execute(select(Client).where(func.lower(Client.email) == email)
                              .order_by(Client.created_at.desc()).limit(1))).scalar_one_or_none()
    owns_client = client is None
    owner = await primary_super_admin(db)
    if client is None:
        client = Client(id=uuid5(identifier, "client"), name=payload.contact.name, email=email,
                        phone=payload.contact.phone, source_channel="blueprint_funnel", referral_source="capital_blueprint",
                        lead_source="other", lead_temperature="warm", stage="lead", lead_intake={},
                        language="Spanish" if payload.locale == "es" else "English",
                        originating_agent_id=owner.id if owner else None, current_agent_id=owner.id if owner else None,
                        client_experience_mode="self_directed")
        db.add(client)
        await db.flush()
    bucket = Bucket(id=uuid5(identifier, "bucket"), name=f"{payload.contact.business_name or payload.contact.name} Blueprint",
                    bucket_type="main_street_intake", client_name=payload.contact.business_name or payload.contact.name,
                    name_sync_mode="linked", purpose="Educational capital blueprint",
                    created_by_id=owner.id if owner else None,
                    ai_context={"experience_mode": "blueprint", "review_type": "main_street_v1",
                                "custom_instructions": "Educational financial blueprint only. No credit decision, approval, tax liability calculation, application submission, or agreement execution."})
    db.add(bucket)
    await db.flush()
    link = BucketUploadLink(id=uuid5(identifier, "room"), bucket_id=bucket.id, token=secrets.token_urlsafe(32),
                            recipient_name=payload.contact.name, recipient_email=email, allow_notes=True,
                            allow_multiple_sessions=True, can_use_ai_chat=True, can_view_ai_tasks=True, expires_at=None)
    client_room._store_passcode(link, client_room._generate_passcode())
    db.add(link)
    requirements = [("business_tax_return", "Most recently filed business tax return")]
    if not mobile_flow:
        requirements.append(("bank_statements", "Business bank evidence"))
    for key, label in requirements:
        db.add(BucketRequestedDocument(bucket_id=bucket.id, name=label, category="financials",
               requirement_key=key, required=False, allow_multiple_files=True, status="requested", is_custom=False))
    await db.flush()
    now = datetime.now(UTC)
    choices = {"email_marketing_consent": payload.email_marketing_consent,
               "lending_updates_consent": payload.lending_updates_consent,
               **onboarding_consent.choices_record(payload, email=email)}
    first_step = 4 if payload.answers.get("public_flow_version") in (2, 3) else 1
    data = {"version": 1, "revision": 1, "current_step": first_step, "answers": payload.answers,
            "start_stamp": _stamp(payload), "owns_client_contact": owns_client,
            "created_at": now.isoformat(), "updated_at": now.isoformat(),
            "token_nonce": secrets.token_hex(16), "token_expires_at": (now + timedelta(days=TOKEN_DAYS)).isoformat()}
    if mobile_flow:
        data["mobile"] = True
        data["answers"] = {key: value for key, value in payload.answers.items()
                            if key not in ("forecast_confirmed_fingerprint", "forecast_cpa_review", "business_age_years")}
    intake = PublicUnderwritingIntake(id=identifier, client_id=client.id, bucket_id=bucket.id,
              bucket_upload_link_id=link.id, token_hash="pending:" + identifier.hex,
              variant="main_street_v1", status="collecting", outcome_status="screening",
              source_kind="public_form", source_detail="Five-minute capital blueprint", referral_source="capital_blueprint",
              full_name=payload.contact.name, email=email, phone=payload.contact.phone,
              business_name=payload.contact.business_name, preferred_language=payload.locale,
              intake_state={"experience_mode": "blueprint", "blueprint": data, "messages": [],
                            "source": "capital_blueprint", "funding_goal": "term_loan", "funding_intent": "working_capital",
                            "lead_type": "main_street", "signup_attribution": _signup_attribution(payload.attribution),
                            "legal_acceptance": {"terms_accepted": True, "privacy_accepted": True,
                                "terms_version": core.TERMS_VERSION, "privacy_version": core.PRIVACY_VERSION,
                                "blueprint_delivery_requested": payload.email_delivery_requested, "credit_pull_authorized": False,
                                **choices, **core._request_audit(request)}})
    intake.token_hash = hashlib.sha256(token_for(intake).encode()).hexdigest()
    db.add(intake)
    await db.flush()
    profile = await core.profiles_service.provision_profile_for_intake(db, intake)
    profile.underwriting_status = "screening"
    if mobile_flow:
        # The initial Playbook connection authorizes data for the forecast.
        profile.plaid_statements_enabled = False
    db.add(Activity(client_id=client.id, actor_label="public_blueprint", kind="blueprint.screening_created",
                    summary="Created a Screening file for a capital blueprint", payload={"intake_id": str(intake.id)}))
    await onboarding_consent.record_choices(db, profile, phone=intake.phone, consenter_name=intake.full_name,
                                          payload=payload, request=request, entry="saving a capital blueprint")
    from app.services import email_marketing
    if not mobile_flow:
        await email_marketing.enroll(db, email=email, consent=payload.email_marketing_consent,
            source="capital_blueprint", program="term_loan", outcome="resource_requested", client_id=client.id,
            intake_id=intake.id, locale=payload.locale)
    receipt = await working_capital_alerts.queue_playbook(db, intake.id)
    await db.commit()
    if receipt is not None and background is not None:
        background.add_task(working_capital_alerts.deliver_receipt, receipt)
    if payload.sms_transactional_consent and not mobile_flow:
        # Claim before provider handoff. A repeated start never texts twice.
        claim = Activity(id=uuid5(identifier, "confirmation_sms"), client_id=client.id,
            actor_label="public_blueprint", kind="blueprint.confirmation_sms",
            summary="Blueprint confirmation text claimed", payload={"intake_id": str(intake.id), "state": "claimed"})
        db.add(claim)
        await db.commit()
        from app.services.sms import send_sms_checked
        message = ("Qualified Commercial: Your capital blueprint is saved. Add documents when ready. This is educational planning, not an approval. Reply STOP to opt out."
                   if payload.locale == "en" else "Qualified Commercial: Guardamos su plan de capital. Agregue documentos cuando este listo. Es orientacion educativa. Responda STOP para cancelar.")
        outcome = await send_sms_checked(db, to_phone=intake.phone, body=message,
            require_consent_kind="transactional", client_id=client.id, profile_id=profile.id,
            intake_id=intake.id, context="blueprint_confirmation")
        claim.payload = {**claim.payload, "state": "sent" if outcome.ok else "failed"}
        await db.commit()
    return state_for(intake, profile, link, token_for(intake))


async def save(db, payload, request):
    intake, profile, link = await authorize(db, payload.blueprint_token, lock=True)
    return await save_authorized(db, intake, profile, link, payload)


async def save_authorized(db, intake, profile, link, payload):
    """Same revisioned save after an existing room PIN has authorized the file."""
    data = dict(blueprint_data(intake))
    _reject_revision(data, payload.expected_revision)
    answers = {**data.get("answers", {}), **payload.answers}
    mobile_flow = blueprint_verification.mobile(intake)
    if mobile_flow:
        answers["public_flow_version"] = 3
        answers.pop("business_age_years", None)
        from app.services.blueprint_forecast import BUSINESS_AGE_BANDS

        if not isinstance(answers.get("business_age_band"), str) or answers["business_age_band"] not in BUSINESS_AGE_BANDS:
            raise HTTPException(422, "Choose a supported business age range.")
        for key in ("forecast_confirmed_fingerprint", "forecast_cpa_review"):
            if payload.answers.get(key) is not None:
                raise HTTPException(422, "Review and confirm this forecast in your private room.")
    resource_assessments.validate_json_object(answers)
    # Unknown is preserved as null; no debt or credit value is invented here.
    for key in ("has_term_loans", "more_than_two_mcas"):
        if key in answers and answers[key] is not None and not isinstance(answers[key], bool):
            raise HTTPException(422, f"{key} must be yes, no, or unknown.")
    from app.services.blueprint_evidence import STATEMENT_ANSWER_KEYS, statement_backed_answers

    chosen_account = answers.get("bank_account_key")
    if chosen_account is not None and not isinstance(chosen_account, str):
        raise HTTPException(422, "Choose a business account from the bank source.")
    if chosen_account != data.get("answers", {}).get("bank_account_key") and "bank_months" not in payload.answers:
        for key in STATEMENT_ANSWER_KEYS:
            answers.pop(key, None)
    if any(payload.answers.get(key) is not None for key in STATEMENT_ANSWER_KEYS):
        from app.services.blueprint_reports import suggested_evidence

        evidence = await suggested_evidence(db, intake, answers=answers)
        # A single linked account may have been selected implicitly in older UI versions.
        if not chosen_account and evidence.get("selected_bank_account_key"):
            answers["bank_account_key"] = evidence["selected_bank_account_key"]
        if "bank_months" in payload.answers and not payload.answers["bank_months"]:
            raise HTTPException(422, "Confirm the extracted bank statement figures from your source.")
        confirmed = statement_backed_answers(answers, evidence)
        if any(payload.answers.get(key) is not None and key not in confirmed for key in STATEMENT_ANSWER_KEYS):
            raise HTTPException(422, "Confirm the current bank figures from a linked account or uploaded statement PDF.")
    if "bank_months" in payload.answers and payload.answers["bank_months"] is None:
        for key in STATEMENT_ANSWER_KEYS:
            answers.pop(key, None)
    data.update(answers=answers, revision=data.get("revision", 1) + 1, updated_at=datetime.now(UTC).isoformat())
    if payload.current_step is not None:
        data["current_step"] = payload.current_step
    if payload.contact is not None:
        changes = payload.contact.model_dump(exclude_unset=True)
        if mobile_flow:
            state = dict(data.get("verification") or {})
            for contact_key, channel in (("phone", "sms"), ("email", "email")):
                if contact_key in changes and changes[contact_key] != getattr(intake, contact_key):
                    for key in (channel, f"{channel}_verified", *(("recovery",) if channel == "sms" else ())):
                        state.pop(key, None)
            data["verification"] = state
        if any(changes.get(k, "valid") is None for k in ("name", "email", "phone")):
            raise HTTPException(422, "Name, email, and phone are required for blueprint delivery.")
        for source, target in (("name", "full_name"), ("email", "email"), ("phone", "phone"), ("business_name", "business_name")):
            if source in changes:
                setattr(intake, target, str(changes[source]).casefold() if source == "email" else changes[source])
        link.recipient_name, link.recipient_email = intake.full_name, intake.email
        client = await db.get(Client, intake.client_id)
        if client is not None and data.get("owns_client_contact"):
            client.name, client.email, client.phone = intake.full_name, intake.email, intake.phone
        bucket = await db.get(Bucket, intake.bucket_id)
        if bucket and bucket.name_sync_mode == "linked":
            bucket.client_name = intake.business_name or intake.full_name
            bucket.name = f"{bucket.client_name} Blueprint"
    intake.intake_state = {**intake.intake_state, "blueprint": data}
    db.add(Activity(id=uuid5(intake.id, f"blueprint.save:{data['revision']}"), client_id=intake.client_id,
        actor_label="public_blueprint", kind="blueprint.saved", summary="Updated saved blueprint answers",
        payload={"intake_id": str(intake.id), "revision": data["revision"], "changed_keys": sorted(payload.answers)}))
    await db.commit()
    return state_for(intake, profile, link)


async def room(db, payload, request):
    from app.routers import dealer_ai_intake as core
    intake, _profile, _link = await authorize(db, payload.blueprint_token)
    loaded = await core._load_admin_dealer_lead(db, intake.id)
    from app.dealer_os.services import client_room
    if client_room.passcode_needs_setup(_link) and payload.secure_room_pin is None:
        raise HTTPException(422, "Choose your six-digit room PIN to continue.")
    result = await core._secure_room_handoff(db, loaded, request, tab="blueprint", new_passcode=payload.secure_room_pin)
    # Do not disclose a server-generated PIN. The client must choose their own.
    result.room_code = None
    if blueprint_verification.mobile(intake):
        return state_for(intake, _profile, _link)
    return result


async def resume(db, email, request):
    from app.config import get_settings
    from app.services.messaging import outbox
    protected = blueprint_verification.configuration()["enabled"]
    if not protected:
        raise HTTPException(503, "Playbook recovery is temporarily unavailable.")
    blueprint_verification.require_waf_origin(request)
    recovery_handle = secrets.token_urlsafe(24)
    intake = (await db.execute(select(PublicUnderwritingIntake).where(
        func.lower(PublicUnderwritingIntake.email) == email.strip().casefold(),
        PublicUnderwritingIntake.intake_state["experience_mode"].astext == "blueprint",
        PublicUnderwritingIntake.archived_at.is_(None)).order_by(PublicUnderwritingIntake.created_at.desc())
        .limit(1).with_for_update())).scalar_one_or_none()
    if intake and blueprint_verification.mobile(intake):
        if protected:
            try:
                recovery_handle = await blueprint_verification.issue(db, intake, None, "recovery")
            except HTTPException as error:
                if error.status_code not in (422, 429, 503):
                    raise
            return {"status": "received", "recovery_id": recovery_handle}
        intake = None
    if intake:
        if protected:
            try:
                await blueprint_verification.reserve_delivery(db, intake, "email", datetime.now(UTC))
            except HTTPException as error:
                if error.status_code != 429:
                    raise
                return {"status": "received", "recovery_id": recovery_handle}
        data = dict(blueprint_data(intake))
        # A public resume request must not log the owner out of an active session.
        data.update(resume_token_nonce=secrets.token_hex(16), resume_token_expires_at=(datetime.now(UTC) + timedelta(days=TOKEN_DAYS)).isoformat())
        intake.intake_state = {**intake.intake_state, "blueprint": data}
        token = token_for(intake, nonce=data["resume_token_nonce"])
        await db.commit()
        origin = getattr(get_settings(), "resource_marketing_url", "https://qualifiedcommercial.com").rstrip("/")
        locale = str(intake.preferred_language or "en")
        locale_prefix = "/es" if locale == "es" else ""
        # Legacy sessions must work while the public site is still being released.
        page = ("/funding-playbook" if data.get("answers", {}).get("public_flow_version") == 2
                else "/business-funding-check?goal=term_loan")
        path = locale_prefix + page
        url = origin + path + "#blueprint=" + token
        draft = outbox.Draft(to=intake.email, subject="Your capital blueprint access" if locale != "es" else "Acceso a su plan de capital",
            body_text=("Continúe su plan guardado y agregue documentos cuando esté listo. Este enlace no incluye el PIN de su sala.\n\n" + url
                       if locale == "es" else "Continue your saved playbook and add documents when ready. Your room PIN is not included.\n\n" + url),
            artifact_locale=locale, secrets=(token,))
        await outbox.deliver_email(db, draft, context="blueprint_resume", template_key="blueprint_resume",
                                  subject=outbox.Subject(client_id=intake.client_id, intake_id=intake.id), durable_handoff=True)
    if protected:
        return {"status": "received", "recovery_id": recovery_handle}
    return {"status": "received", "message": "If a saved blueprint matches, its access link will be emailed to the saved recipient."}


async def recover(db, handle, code):
    intake = (await db.execute(select(PublicUnderwritingIntake).where(
        PublicUnderwritingIntake.intake_state["blueprint"]["verification"]["recovery"]["handle"].astext == handle,
        PublicUnderwritingIntake.archived_at.is_(None),
    ).with_for_update())).scalar_one_or_none()
    if intake is None or not blueprint_verification.mobile(intake):
        raise HTTPException(403, "The code could not be verified.")
    await blueprint_verification.verify(db, intake, "recovery", code, handle)
    data = dict(blueprint_data(intake))
    data.update(resume_token_nonce=secrets.token_hex(16),
                resume_token_expires_at=(datetime.now(UTC) + timedelta(days=TOKEN_DAYS)).isoformat())
    intake.intake_state = {**intake.intake_state, "blueprint": data}
    token = token_for(intake, nonce=data["resume_token_nonce"])
    intake, profile, link = await authorize(db, token)
    await db.commit()
    return state_for(intake, profile, link, token)


async def change_type(db, intake_id, payload, request, user):
    from app.routers import dealer_ai_intake as core
    from app.services import application_profiles as profiles
    if user.role not in {Role.SUPER_ADMIN, Role.LOAN_EXEC}:
        raise HTTPException(403, "Only the funding team can change a Screening file type.")
    profile = await profiles.resolve_profile(db, "intake", intake_id, user)
    profile = (await db.execute(select(ApplicationProfile).where(ApplicationProfile.id == profile.id)
               .with_for_update())).scalar_one_or_none()
    intake = (await db.execute(select(PublicUnderwritingIntake).where(PublicUnderwritingIntake.id == intake_id)
              .with_for_update())).scalar_one_or_none()
    if not intake or not is_blueprint(intake) or profile.underwriting_status != "screening" or profile.loan_id or profile.deal_id:
        raise HTTPException(409, "Only an unpromoted blueprint Screening file can change type here.")
    data = dict(blueprint_data(intake))
    _reject_revision(data, payload.expected_revision)
    old_variant = intake.variant
    variant = core._ADMIN_VARIANT_CONSTANTS[payload.target_type]
    vertical = "dealer" if payload.target_type == "dealer" else "real_estate" if payload.target_type in {"real_estate", "foreclosure_rescue"} else "main_street"
    from app.lead_types import normalize_funding_intent
    intent = normalize_funding_intent(payload.funding_intent) if payload.funding_intent else ("mca_refinance" if payload.target_type == "mca_refinance" else "working_capital" if vertical == "main_street" else "real_estate" if vertical == "real_estate" else "general_capital")
    now = datetime.now(UTC)
    data.update(revision=data.get("revision", 1) + 1, converted_at=now.isoformat(), converted_by=str(user.id), previous_variant=old_variant)
    intake.variant = variant
    intake.result_snapshot = None
    intake.latest_review_id = None
    intake.intake_state = {**intake.intake_state, "experience_mode": "application", "lead_type": vertical,
                          "application_completion": "client", "funding_goal": "term_loan" if payload.target_type == "main_street" else payload.target_type,
                          "main_street_details": {"intent": "refinance_debt" if intent == "mca_refinance" else intent, "industry": "other"},
                          "funding_intent": intent, "blueprint": data,
                          "file_type_change": {"from": old_variant, "to": variant, "reason": payload.reason, "at": now.isoformat()}}
    profile.vertical, profile.funding_category = vertical, intent
    bucket = await db.get(Bucket, intake.bucket_id)
    bucket.bucket_type = {"dealer": "dealer_ai_intake", "real_estate": "real_estate_ai_intake", "main_street": "main_street_intake", "mca_refinance": "mca_refinance_intake", "foreclosure_rescue": "commercial_foreclosure_rescue"}[payload.target_type]
    bucket.ai_context = {"review_type": variant, "intent": intent, "experience_mode": "application"}
    for selection in (await db.execute(select(ApplicationProgramSelection).where(
            ApplicationProgramSelection.profile_id == profile.id, ApplicationProgramSelection.removed_at.is_(None)))).scalars().all():
        selection.removed_at, selection.removed_by_user_id = now, user.id
    requests = list((await db.execute(select(BucketRequestedDocument).where(
            BucketRequestedDocument.bucket_id == bucket.id))).scalars().all())
    for req in requests:
        req.required = False
    if payload.target_type == "main_street":
        from app.services.main_street_programs import documents_for, normalize_intent
        templates = documents_for(normalize_intent(intent), "other")
    elif payload.target_type == "dealer":
        templates = core.REQUIRED_DOCUMENTS
    elif payload.target_type == "mca_refinance":
        templates = core.MCA_REQUIRED_DOCUMENTS
    else:
        templates = core.REAL_ESTATE_REQUIRED_DOCUMENTS
    by_name = {row.name: row for row in requests}
    for template in templates:
        existing = by_name.get(template["name"])
        if existing:
            existing.required = template.get("required", True)
        else:
            db.add(BucketRequestedDocument(bucket_id=bucket.id, name=template["name"],
                category=template.get("category"), description=template.get("description", ""),
                requirement_key=template.get("requirement_key"), required=template.get("required", True),
                allow_multiple_files=template.get("allow_multiple_files", False), status="requested", is_custom=False))
    profile.program_selection_mode = "auto"
    profile.program_selection_locked_at = None
    profile.program_selection_locked_by_user_id = None
    profile.classification_revision = (profile.classification_revision or 1) + 1
    await profiles.log_profile_action(db, profile, user, "file.type_changed", f"Changed Screening file from {old_variant} to {variant}",
                                     metadata={"reason": payload.reason, "from": old_variant, "to": variant})
    await db.commit()
    return {"intake_id": str(intake.id), "profile_id": str(profile.id), "bucket_id": str(bucket.id),
            "variant": variant, "vertical": vertical, "lifecycle": "screening", "revision": data["revision"], "mode": "application"}
