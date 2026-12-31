"""Encrypted, typed inputs for one explicitly requested guided UltraFlex start.

Decryption is confined to the verified portal review. These are application
answers, never chat history, model context, prompts or identity documents.
"""

import json
import re
import secrets
from datetime import UTC

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from app.schemas.ultraflex_draft import DraftBusiness, DraftLoan, SaveDraft
from app.services.concierge import state
from app.services.ultraflex_verification import digest

DISCLOSURE = "uf-draft-v2"
_FIELDS = {"legal_name", "amount_requested", "start_month", "start_year"}
_CONTACT = re.compile(
    r"\b(?:https?|www|password|ssn|ein|passport|account number|contraseña|pasaporte)\b"
    r"|\.[a-z]{2,}(?:\s|$)", re.I,
)


def valid(details, occurred):
    """Reject unrecognized input as a unit. Never infer a date, identity or amount."""
    if type(details) is not dict or not details or not details.keys() <= _FIELDS:
        return False
    if "legal_name" in details:
        name = details["legal_name"]
        if (
            type(name) is not str
            or not 2 <= len(name) <= 50
            or name != " ".join(name.split())
            or not any(c.isalpha() for c in name)
            or any(not (c.isalpha() or c in "0123456789 .,&'-’()") for c in name)
            or sum(c.isdigit() for c in name) > 3
            or _CONTACT.search(name)
        ):
            return False
    if "amount_requested" in details:
        amount = details["amount_requested"]
        if type(amount) is not int or not 50000 <= amount <= 250000 or amount % 1000:
            return False
    if "start_month" in details or "start_year" in details:
        year, month = details.get("start_year"), details.get("start_month")
        when = state.utc(occurred).astimezone(UTC)
        if (
            type(year) is not int or type(month) is not int
            or not 1800 <= year <= 2100 or not 1 <= month <= 12
            or (year, month) > (when.year, when.month)
        ):
            return False
    return True


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


def _aad(recipient, event, binding, occurred):
    return canonical([
        DISCLOSURE, recipient, event, binding, state.utc(occurred).astimezone(UTC).isoformat()
    ]).encode()


def _cipher():
    # Derive a separate domain key from the existing UltraFlex secret.
    return AESGCM(bytes.fromhex(digest("owner-draft-seal", DISCLOSURE)))


def seal(recipient, event, binding, occurred, purpose, details):
    nonce = secrets.token_bytes(12)
    data = canonical({"purpose": purpose, "details": details}).encode()
    return nonce + _cipher().encrypt(nonce, data, _aad(recipient, event, binding, occurred))


def guided(draft):
    initial = draft.verification.get("quick_start") or {}
    return (
        initial.get("owner_draft") is True
        and draft.verification.get("application_flow") == "banking_first"
        and draft.verification.get("flow") == "sms_first"
        and not draft.verification.get("banking_complete")
        and not draft.applicant_role and not draft.owners
        and not draft.bank_qualified_at and not draft.middesk_prefill_id
        and not (draft.business or {}).get("confirmed")
    )


def choices(item, draft, intake, purposes):
    """Filter before display, then recompute and bind the identical set on acceptance."""
    body = item.encrypted_details
    aad = _aad(item.recipient_key, item.event_key, item.contact_binding, item.occurred_at)
    try:
        data = json.loads(_cipher().decrypt(body[:12], body[12:], aad))
    except (InvalidTag, ValueError):
        return None
    details, purpose = data["details"], data["purpose"]
    if not valid(details, item.occurred_at) or (purpose is not None and purpose not in purposes):
        return None
    business, loan = draft.business or {}, draft.loan or {}
    if intake.business_name != (business.get("legal_name") or "UltraFlex application"):
        # An operator changed the file independently. Saving a business
        # snapshot must never put back an earlier business name.
        return None
    if business.get("legal_name") not in (None, ""):
        details.pop("legal_name", None)
    if any(business.get(k) is not None for k in ("start_month", "start_year")):
        details.pop("start_month", None)
        details.pop("start_year", None)
    if loan.get("amount_requested") is not None or intake.requested_loan_amount is not None:
        details.pop("amount_requested", None)
    if loan.get("purpose") not in (None, "") or loan.get("use_of_funds") not in (None, []):
        purpose = None
    if not details:
        return None
    return {"details": details, **({"purpose": purpose} if purpose else {})}


def patch(draft, selected):
    """The draft save merges the loan but replaces the business, so preserve its other fields."""
    details = selected["details"]
    business = {k: v for k, v in details.items() if k != "amount_requested"}
    loan = {"amount_requested": details["amount_requested"]} if "amount_requested" in details else {}
    if purpose := selected.get("purpose"):
        loan.update(purpose=purpose, use_of_funds=[purpose])
    return SaveDraft(
        revision=draft.revision,
        business=DraftBusiness(**{**(draft.business or {}), **business}) if business else None,
        loan=DraftLoan(**loan) if loan else None,
    )
