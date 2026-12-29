"""A read-only UltraFlex projection for the authenticated form and scoped staff.

Keep the application, owner records and original messages on this side of the
boundary. Portal guidance is never a message template. Bedrock can rank a pair
of safe actions for staff but cannot write text, follow a link or invoke tools.
"""

from __future__ import annotations

import asyncio
import json
import re
import unicodedata
from typing import Literal

from pydantic import BaseModel, ConfigDict
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.application_profile import ApplicationProfile
from app.models.bucket import Bucket, BucketFile, BucketRequestedDocument
from app.models.public_underwriting_intake import PublicUnderwritingIntake
from app.models.quidity_submission import QuiditySubmission
from app.models.ultraflex_draft import UltraFlexDraft
from app.services import ultraflex_owner_authorizations as authorizations
from app.services.ai import bedrock_client
from app.services.communication_scope import canonical_phone
from app.services.intake_lifecycle import intake_workspace_state
from app.services.sms.optout import is_opt_out_keyword
from app.services.ultraflex_progress import _statement_buckets, saved_steps
from app.services.ultraflex_sessions import CASE_STATE_KEY

GUIDANCE_VERSION = "ultraflex-concierge-v2"

Stage = Literal["started", "verification", "pin", "banking", "application", "review", "submitted", "inactive"]
Step = Literal[
    "contact", "business", "verification", "pin", "banking", "applicant", "owners",
    "owner_authorization", "owner_documents", "statements", "loan", "email", "submit",
    "review", "submitted",
]
State = Literal[
    "missing", "incomplete", "in_progress", "connected", "verified", "found",
    "received", "complete", "submitted", "review", "needs_attention", "not_connected",
]
Intent = Literal["stop", "sensitive", "handoff", "callback", "status", "next", "resume"]


class Progress(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    stage: Stage
    missing: list[Step]
    completed: list[Step]
    next_step: Step
    status: dict[Step | Literal["connection", "phone"], State]
    submitted: bool
    review: bool
    inactive: bool


async def _file(db, draft, intake):
    """Recheck the file lineage. The caller must first authorize the session or staff scope."""
    if (
        not draft.intake_id or draft.intake_id != intake.id or draft.bucket_id != intake.bucket_id
        or not intake.client_id or intake.archived_at or not draft.profile_id
        or (intake.intake_state or {}).get("experience_mode") != "ultraflex_staged"
        or (draft.room_link_id and draft.room_link_id != intake.bucket_upload_link_id)
        or not canonical_phone(draft.phone) or canonical_phone(draft.phone) != canonical_phone(intake.phone)
        or draft.email.casefold() != intake.email.casefold()
    ):
        raise ValueError("Application unavailable")
    profile = (await db.execute(
        select(ApplicationProfile.id, ApplicationProfile.underwriting_status)
        .join(Bucket, Bucket.id == ApplicationProfile.primary_bucket_id)
        .where(
            ApplicationProfile.id == draft.profile_id, ApplicationProfile.intake_id == intake.id,
            ApplicationProfile.client_id == intake.client_id, ApplicationProfile.dealer_id.is_(None),
            Bucket.id == intake.bucket_id,
            Bucket.archived_at.is_(None),
        )
    )).one_or_none()
    if profile is None:
        raise ValueError("Application unavailable")
    return profile


async def _owner_requirements(db, draft, status, source):
    # Match /submit using only the current roster and distinct received slots.
    # The owner authorization service also invalidates stale roster fingerprints.
    slots = {authorizations.OWNER_LICENSE + str(owner["id"]) for owner in draft.owners}
    file, slot = BucketFile, BucketRequestedDocument
    received = await db.scalar(
        select(func.count(func.distinct(slot.requirement_key)))
        .select_from(file).join(slot, slot.id == file.requested_document_id)
        .where(
            slot.bucket_id == draft.bucket_id, file.bucket_id == draft.bucket_id,
            slot.requirement_key.in_(slots), file.source_detail == source,
            file.status == "uploaded", file.deleted_at.is_(None),
        )
    )
    if len(slots) > 1:
        others = (await authorizations.statuses(db, draft))[1:]
        if all(owner["status"] == "authorized" for owner in others):
            status["owner_authorization"] = "verified"
        elif any(owner["status"] == "invited" for owner in others):
            status["owner_authorization"] = "in_progress"
        else:
            status["owner_authorization"] = "incomplete"
    status["owner_documents"] = (
        "received" if received == len(slots) else "incomplete" if received else "missing"
    )


async def project(
    db: AsyncSession, draft: UltraFlexDraft, intake: PublicUnderwritingIntake, *, inactive: bool = False,
) -> Progress:
    """Recompute from server receipts on every read. Never trust a UI index or cached percent."""
    # Reuse the banking screen's read-only checks, without loading /status payloads,
    # requesting a new pull, re-screening, decrypting identity or reading file names.
    from app.routers import ultraflex_application as application

    profile = await _file(db, draft, intake)
    state = intake.intake_state
    case = state.get(CASE_STATE_KEY) or {}
    submitted = bool(draft.submitted_at or case.get("submitted_at"))
    status = {
        "phone": "verified" if draft.sms_verified_at else "missing",
        "email": "verified" if draft.email_verified_at else "missing",
    }
    # Staff can close, promote or move a file into underwriting independently
    # of the staged submit endpoint. Never infer submission or expose a decision.
    workspace, _ = intake_workspace_state(
        bucket_archived_at=None, intake_status=intake.status, outcome_status=intake.outcome_status,
        underwriting_status=profile.underwriting_status,
    )
    moved_on = (
        workspace != "active" or intake.outcome_status == "closed" or intake.promoted_loan_id
        or profile.underwriting_status == "closed_won"
        or (not submitted and (intake.outcome_status != "screening" or profile.underwriting_status != "screening"))
    )
    review = bool(moved_on or case.get("enhanced_program") or case.get("result") or case.get("manual_review")
                  or case.get("bank_outcome") == "not_matched")
    if submitted:
        # Match /status for review holds. No submission snapshots or lender results.
        delivery_status = await db.scalar(
            select(QuiditySubmission.status).where(QuiditySubmission.profile_id == profile.id)
            .order_by(QuiditySubmission.created_at.desc(), QuiditySubmission.id.desc()).limit(1)
        )
        review = review or delivery_status in {"needs_attention", "pending_completion"}
        status["submitted"] = "submitted"
    if review:
        status["review"] = "review"
    if submitted or review:
        terminal = "review" if review else "submitted"
        return Progress(
            stage=terminal, next_step=terminal, status=status, missing=[],
            completed=["submitted"] if submitted else [], submitted=submitted, review=review, inactive=False,
        )

    saved = set(saved_steps(draft, state))
    for key in ("contact", "business", "verification", "pin", "banking", "applicant", "owners", "loan"):
        status[key] = "complete" if key in saved else "missing"
    if "business" not in saved:
        status["business"] = "found" if draft.middesk_prefill_id else "incomplete" if draft.business else "missing"
    if "verification" in saved:
        status["verification"] = "verified"
    if "owners" not in saved and draft.owners:
        status["owners"] = "incomplete"
    if "loan" not in saved and draft.loan:
        status["loan"] = "incomplete"
    status["statements"] = "missing"
    if "pin" in saved and "verification" in saved:
        # An imported asset report can satisfy screening before original PDFs
        # arrive. Conversely, removed PDFs must not count toward final submission.
        plaid = await application._plaid_stage(db, draft, profile)
        manual = await application._manual_bank_statement_count(db, draft)
        ready = plaid == "ready" or manual >= application.REQUIRED_BANK_STATEMENTS
        status["connection"] = (
            "connected" if plaid in {"ready", "analyzing", "importing"}
            else "needs_attention" if plaid == "needs_attention" else "not_connected"
        )
        if draft.bucket_id in await _statement_buckets(db, {draft.bucket_id}):
            status["statements"] = "received"
        elif plaid in {"analyzing", "importing"}:
            status["statements"] = "in_progress"
        elif manual:
            status["statements"] = "incomplete"
        choices = ((case.get("evidence") or {}).get("assessment") or {}).get("account_choices") or []
        verified = [choice for choice in choices if choice.get("verified") and choice.get("key")]
        if not (ready and "banking" in saved and application._can_continue_banking(case, verified)):
            status["banking"] = (
                "incomplete" if ready or manual else "in_progress" if plaid in {"analyzing", "importing"}
                else "needs_attention" if plaid == "needs_attention" else "missing"
            )
        if "owners" in saved and draft.applicant_role != "representative":
            await _owner_requirements(db, draft, status, application.SOURCE)
    else:
        status["banking"] = "missing"

    # Representatives save details for staff. Only a business owner can submit.
    order = (
        "contact", "business", "verification", "pin", "banking", "applicant", "owners",
        "owner_authorization", "owner_documents", "statements", "loan", "email",
    )
    completed = [k for k in order if status.get(k) in {"verified", "received", "complete"}]
    missing = [k for k in order if k in status and k not in completed]
    next_step = missing[0] if missing else "review" if draft.applicant_role == "representative" else "submit"
    review = next_step == "review"
    inactive = inactive and not review
    stage = (
        "review" if review else "inactive" if inactive
        else "started" if next_step in {"contact", "business"}
        else next_step if next_step in {"verification", "pin", "banking"}
        else "application"
    )
    return Progress(
        stage=stage, next_step=next_step, status=status, completed=completed,
        missing=missing, submitted=False, review=review, inactive=inactive,
    )


# Local classification is deliberately one way. Unrecognized text, attachments
# and sensitive questions never need a model to decide how to handle them.
# "Alto" and "baja" can describe rates. Cancellation may refer to the
# application itself. Require a complete command or an explicit contact phrase.
_STOP_COMMAND = re.compile(
    r"(?:(?:por favor|favor de|please) )?"
    r"(?:alto|baja|basta|cancelar|cancela|cancelen?|cancel|end|quit|no)"
    r"(?: por favor| please| gracias| thanks)?"
)
_STOP = re.compile(
    r"\b(?:stopall|stop(?! (?:my |the |this )?(?:application|loan|payments?|paying|making payments)\b)|"
    r"(?:stop|cancel) (?:my |the |this )?(?:application |loan |payment |text )?"
    r"(?:alerts?|updates?|notifications?|messages?|reminders?|texts?|calls?)|"
    r"unsubscribe|opt\s*out|revoke|remove me|take me off|leave me alone|"
    r"(?:take (?:my|this) number off|remove (?:my|this) number)|"
    r"(?:do not|dont|don t|never|quit|no more|end|cancel) (?:send|call|text|messag|contact|reach|sms|whatsapp)\w*|"
    r"(?:no longer|don t|dont|do not) want (?:any |to receive )?(?:more )?(?:texts|messages|calls|sms)|"
    r"wrong number|not interested|dnc|basta|"
    r"(?:dame|deme|denme|darme|darse|dar) de baja(?! (?:de )?(?:mi |la |esta )?(?:solicitud|aplicacion|prestamo)\b)|"
    r"(?:alto|baja|cancelar|cancela|cancelen?) (?:a |de )?(?:los |las |mis |la |mi )?"
    r"(?:mensajes?|textos?|llamadas?|sms|whatsapp|suscripcion|notificaciones)|"
    r"(?:para|pare|paren|deja|deje|dejen)(?:me)? de (?:enviar|manda|escrib|llama|contact)\w*|"
    r"(?:borra|elimina|quita|borren|eliminen|quiten)(?:me| mi numero)|numero equivocado|no me interesa|"
    r"no (?:me )?(?:(?:quiero|deseo) (?:recibir |que (?:me )?)?|mas )?"
    r"(?:vuelv(?:as?|an) a )?(?:mas )?(?:envi|mand|escrib|llam|contact|mensaj|texto|sms|whatsapp)\w*)\b"
)
_PRIVATE = re.compile(
    r"[\d@$€£]|https?://|\b(?:ssn|ein|social security|seguro social|dob|fecha de nacimiento|"
    r"pin|otp|passcode|password|contrasena|codigo|token|account|cuenta|tarjeta|card|credit|credito|"
    r"balance|saldo|routing|deposit\w*|income|ingresos|statement\w*|bank|banco|licen[sc]\w*|tax\w*|impuesto\w*)\b"
)


def classify_inbound(text: str) -> Intent:
    """Never return the message, or any part of it, to a caller building model inputs."""
    folded = "".join(
        char for char in unicodedata.normalize("NFKD", text or "").casefold()
        if not unicodedata.combining(char) and unicodedata.category(char) != "Cf"
    )
    message = re.sub(r"[\W_]+", " ", folded).strip()
    if is_opt_out_keyword(folded) or _STOP_COMMAND.fullmatch(message) or _STOP.search(message):
        return "stop"
    if _PRIVATE.search(folded):
        return "sensitive"
    if message in {
        "call", "callback", "call me", "please call me", "call me please",
        "can someone call me", "could someone call me", "can you call me", "could you call me",
        "llamame", "llamenme", "llameme", "quiero una llamada", "por favor llameme",
        "me pueden llamar", "me puede llamar", "pueden llamarme", "puede llamarme",
    }:
        return "callback"
    if message in {"status", "application status", "what is my status", "estado", "como va mi solicitud"}:
        return "status"
    if message in {"next", "next step", "what s next", "what is missing", "what do i need",
                   "siguiente", "que falta", "que sigue", "que necesito"}:
        return "next"
    if message in {"resume", "continue", "resume application", "continuar", "reanudar", "retomar"}:
        return "resume"
    return "handoff"


# These instructions belong exclusively in the authenticated application.
_GUIDANCE = {
    "contact": ("Save your contact details.", "Guarde sus datos de contacto."),
    "business": ("Check the business details and confirm them.", "Revise y confirme los datos del negocio."),
    "verification": ("Verify your contact details in the form. Keep the code private.",
                     "Verifique sus datos de contacto en el formulario. No comparta el código."),
    "pin": ("Choose your six-digit PIN here. Keep it private.",
            "Elija aquí su PIN de seis dígitos. No lo comparta."),
    "banking": ("Connect your business bank or upload three original statement PDFs here.",
                "Conecte su banco comercial o suba aquí tres estados de cuenta originales en PDF."),
    "applicant": ("Confirm who is applying and their direct contact details.",
                  "Confirme quién presenta la solicitud y sus datos de contacto directo."),
    "owners": ("Save the owners’ contact details and check that ownership adds up to 100%.",
               "Guarde los datos de contacto de los propietarios y compruebe que la participación sume el 100 %."),
    "owner_authorization": ("Check the invitations in Owners. Each co-owner completes their own authorization.",
                            "Revise las invitaciones en Propietarios. Cada copropietario debe completar su propia autorización."),
    "owner_documents": ("Check the secure upload for each owner’s license. Co-owners can use their invitations.",
                        "Revise la carga segura de las licencias. Los copropietarios pueden usar sus invitaciones."),
    "statements": ("Check Business banking for three distinct original statement PDFs before submitting.",
                   "Compruebe en Información bancaria que haya tres estados de cuenta originales distintos en PDF antes de enviar."),
    "loan": ("Review the amount, revenue and use of funds in Loan details.",
             "Revise el monto, los ingresos y el uso de los fondos en Detalles del préstamo."),
    "email": ("Verify your email in the form before finishing. Keep the code private.",
              "Verifique su correo en el formulario antes de terminar. No comparta el código."),
    "submit": ("Review your answers and authorizations. Only you can decide whether to submit.",
               "Revise sus respuestas y autorizaciones. Solo usted decide si envía la solicitud."),
    "submitted": ("Your application was submitted. Check this secure page for updates.",
                  "Su solicitud se envió. Consulte esta página segura para ver las novedades."),
    "review": ("Check your secure file or ask our team for help with the review.",
               "Consulte su expediente seguro o pida ayuda a nuestro equipo con la revisión."),
}


def explain(progress: Progress, locale: str, intent: str = "next") -> str:
    """Only for the verified application session. No model-generated prose."""
    es = int(locale == "es")
    if intent in {"handoff", "callback", "human"}:
        return ("Our team can help by phone. Keep personal details in this secure form.",
                "Nuestro equipo puede ayudarle por teléfono. Ingrese sus datos personales solo en este formulario seguro.")[es]
    if progress.submitted:
        answer = _GUIDANCE["submitted"][es]
        if progress.review:
            answer += " " + _GUIDANCE["review"][es]
        return answer
    step = progress.next_step
    if progress.review:
        return _GUIDANCE["review"][es]
    status = progress.status
    answer = _GUIDANCE[step][es]
    if step in {"banking", "statements", "owner_authorization"} and status.get(step) == "in_progress":
        if step == "owner_authorization":
            answer = ("An owner invitation is pending. Check the other invitations in Owners.",
                      "Hay una invitación pendiente. Revise las demás en Propietarios.")[es]
        else:
            answer = ("Your bank is connected. The import is in progress. Check back before uploading again.",
                      "Su banco está conectado. La importación sigue en curso. Revise el estado antes de volver a subir archivos.")[es]
    elif step == "banking" and status.get("connection") == "needs_attention":
        answer = ("Check your bank connection in the secure form or use the manual upload option.",
                  "Revise la conexión bancaria en el formulario seguro o use la opción de carga manual.")[es]
    elif step == "banking" and status.get("banking") == "incomplete":
        answer = ("Return to Business banking to check the files and complete any account selection shown.",
                  "Vuelva a Información bancaria para revisar los archivos y seleccionar la cuenta si se le solicita.")[es]
    elif step == "business" and status.get("business") == "found":
        answer = ("A business record was found. Review the details before confirming.",
                  "Encontramos un registro del negocio. Revise los datos antes de confirmarlos.")[es]
    if intent == "status":
        if status.get("statements") == "received":
            return ("The original statement PDFs were received. ", "Recibimos los estados de cuenta originales en PDF. ")[es] + answer
        if status.get("connection") == "connected" and status.get("banking") == "complete":
            return ("Your bank is connected. ", "Su banco está conectado. ")[es] + answer
        return ("Your application is saved. ", "Su solicitud está guardada. ")[es] + answer
    return answer


def secure_checklist(progress: Progress, locale: str) -> list[dict[str, str]]:
    """Return private instructions only for this authenticated file, in action order."""
    if progress.review or progress.submitted:
        return []
    items = []
    for step in progress.missing or [progress.next_step]:
        # A pending import can also satisfy the statement step. Do not ask twice.
        if step == "statements" and "banking" in progress.missing:
            continue
        scoped = progress.model_copy(update={"next_step": step})
        items.append({"step": step, "instruction": explain(scoped, locale)})
    return items


def _actions(progress: Progress, intent: str) -> tuple[str, ...]:
    # Fixed safety branches cannot be changed by Bedrock.
    if intent == "stop":
        return ()
    if intent == "sensitive":
        return ("secure",)
    if progress.review or progress.submitted or intent not in {
        "status", "missing", "next", "resume", "welcome", "inactive",
    }:
        return ("staff",)
    if progress.status.get(progress.next_step) == "in_progress":
        return ("check", "help")
    if progress.inactive or intent in {"resume", "inactive"}:
        return ("resume", "help")
    if intent == "status":
        return ("check", "help")
    if progress.next_step in {"owner_documents", "statements"}:
        return ("upload", "help")
    if progress.next_step in {"pin", "verification", "email"}:
        return ("verify", "help")
    return ("guide", "help")


_MESSAGES = {
    "secure": ("Keep private details in the secure form. Ask our team for help there.",
               "Ingrese datos privados solo en el formulario seguro. Pida ayuda allí."),
    "staff": ("Our team can help. Use the secure form for private details.",
              "Nuestro equipo puede ayudarle. Use el formulario seguro para datos privados."),
    "check": ("Check your application securely here.", "Consulte su solicitud de forma segura aquí."),
    "resume": ("Ready to continue your application?", "¿Desea continuar con su solicitud?"),
    "guide": ("Sign in to see your saved checklist and continue.", "Inicie sesión para ver su lista de pendientes y continuar."),
    "upload": ("Use only the secure form for uploads.", "Use solo el formulario seguro para subir archivos."),
    "verify": ("Verify privately in the form. Never share codes.",
               "Verifíquese en el formulario. Nunca comparta códigos."),
    "help": ("Need help with the next step?", "¿Necesita ayuda con el próximo paso?"),
}


def _render(locale: str, action: str) -> str:
    return render_draft(locale, _MESSAGES[action])


def render_draft(locale: str, copy: tuple[str, str]) -> str:
    # This is a public switch for the normal resume UX, never a challenge,
    # session token, customer identifier, campaign parameter or private room link.
    es = int(locale == "es")
    url = "https://qualifiedcommercial.com" + ("/es" if es else "") + "/ultraflex?resume=1#apply"
    intro = ("Qualified Commercial AI", "IA de Qualified Commercial")[es]
    footer = ("HUMAN for staff. STOP to opt out.", "PERSONA para ayuda. STOP para cancelar.")[es]
    return f"{intro}. {copy[es]} {url} {footer}"


def draft_text(progress: Progress, locale: str, intent: str = "next") -> str:
    actions = _actions(progress, intent)
    return _render(locale, actions[0]) if actions else ""


async def suggest(
    progress: Progress, locale: str, intent: str = "next", *, use_bedrock: bool = False,
) -> tuple[str, bool]:
    """Select a staff draft, never send. Return whether a valid model choice was used."""
    actions = _actions(progress, intent)
    fallback = draft_text(progress, locale, intent)
    if not use_bedrock or len(actions) < 2:
        return fallback, False
    # Map to constants instead of serializing a draft, inbound body, IDs, locale,
    # intent, arbitrary strings, financial evidence or even the whole projection.
    waiting = progress.status.get(progress.next_step) == "in_progress"
    phase = (
        "paused" if progress.inactive else "waiting" if waiting
        else "setup" if progress.stage in {"started", "verification", "pin"} else "form"
    )
    # Allowlist again here instead of trusting a possibly mutated dictionary.
    state = next(
        (key for key in ("in_progress", "missing", "incomplete", "needs_attention", "found")
         if progress.status.get(progress.next_step) == key), "review_form"
    )
    payload = {
        "phase": phase, "state": state, "language": "es" if locale == "es" else "en",
        "request": "status" if intent == "status" else "continue", "options": list(actions),
    }
    try:
        async with asyncio.timeout(4):
            client = await asyncio.to_thread(bedrock_client.get_client)
            reply = await client.messages.create(
                model=bedrock_client.model_light(), max_tokens=12, temperature=0,
                system=(
                    "Choose one option for an application assistant. guide points to a next step, "
                    "check opens status, resume invites continuation, help offers staff assistance, "
                    "upload and verify direct private actions into the secure form. "
                    "Reply only with one exact option from options."
                ),
                messages=[{"role": "user", "content": json.dumps(payload)}],
            )
        if len(reply.content) == 1 and reply.content[0].type == "text":
            choice = reply.content[0].text.strip()
            if choice in actions:
                return _render(locale, choice), True
    except Exception:
        # Provider exceptions can include request text. Never echo or log them.
        pass
    return fallback, False
