# ruff: noqa: B008
"""Pre-qualification letter approval workflow.

Borrower submits → status=pending → operator reviews/edits → status=approved
(PDF rendered + uploaded to S3) | rejected (admin_notes saved as reason).

Endpoint surface:

  POST   /loans/{loan_id}/prequal-requests       borrower, attaches to existing loan
  POST   /prequal-requests                        borrower, ALSO spawns a Loan stub
  GET    /loans/{loan_id}/prequal-requests       per-loan list (scoped)
  GET    /me/prequal-requests                    borrower's own list
  GET    /admin/prequal-requests                 funding queue (broker-scoped or firm-wide)
  PUT    /admin/prequal-requests/{id}/approve    render PDF + flip status
  PUT    /admin/prequal-requests/{id}/reject     flip status with required reason

LTV is enforced ONLY on approve (not on submit) — borrowers can ask for
whatever; the underwriter is the one bound by the matrix.
  DSCR:   80% cap → 0.80
  Bridge: 85% cap → 0.85
"""

from __future__ import annotations

import asyncio
import logging
import re
import secrets
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel, Field
from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.config import get_settings
from app.db import get_db
from app.deps import CurrentUser
from app.enums import LoanPurpose, LoanStage, LoanType, PropertyType, Role
from app.models.activity import Activity
from app.models.app_settings import AppSettings
from app.models.broker import Broker
from app.models.client import Client
from app.models.loan import Loan
from app.models.prequal_request import PrequalRequest
from app.models.user import User
from app.schemas.prequal import (
    PrequalRequestApprove,
    PrequalRequestCreate,
    PrequalRequestRead,
    PrequalRequestReject,
    PrequalRequestStartCreate,
    PrequalSellerOutcome,
)
from app.services import calendar_emitter, prequal_pdf
from app.services import stored_signatures as stored_sigs
from app.services.activity_log import mark_loan_dirty
from app.services.contact_safety import is_retired_phone

router = APIRouter(tags=["prequal"])
log = logging.getLogger(__name__)


# ── helpers ─────────────────────────────────────────────────────────────

# Per-product LTV ceilings the underwriter is bound by on approve.
# Note: DSCR refi runs tighter than purchase (5pt haircut) — typical
# secondary-market spread for cash-out / rate-and-term seasoning risk.
# Fix & Flip uses LTP (loan-to-purchase) here, not LTC + ARV — the prequal
# letter is for the OFFER stage so we deliberately don't expose ARV /
# rehab leverage that would tip the seller.
LTV_CAPS: dict[str, float] = {
    "dscr_purchase": 0.80,
    "dscr_refi": 0.75,
    "fix_flip": 0.85,
    "bridge": 0.85,
}


def _loan_type_to_enum(prequal_type: str) -> LoanType:
    """Map prequal sub-typed loan_type → canonical LoanType enum used by
    the loans table when the prequal converts on offer-accepted."""
    if prequal_type in ("dscr_purchase", "dscr_refi"):
        return LoanType.DSCR
    if prequal_type == "fix_flip":
        return LoanType.FIX_AND_FLIP
    return LoanType.BRIDGE


def _loan_purpose_for(prequal_type: str) -> LoanPurpose:
    """DSCR Refinance → RATE_TERM_REFI on the spawned loan; everything
    else is a PURCHASE."""
    if prequal_type == "dscr_refi":
        return LoanPurpose.RATE_TERM_REFI
    return LoanPurpose.PURCHASE


def _gen_deal_id() -> str:
    """Match the format used in routers/loans.py:_gen_deal_id."""
    return f"L-{secrets.randbelow(9000) + 1000}"


def _normalize_address(addr: str) -> str:
    """Cheap fuzzy-match key for 'do we already have a loan at this address'.
    Lowercase, strip non-alphanumerics, collapse whitespace."""
    return re.sub(r"\s+", " ", re.sub(r"[^a-z0-9\s]", "", addr.lower())).strip()


def _to_read(req: PrequalRequest) -> PrequalRequestRead:
    """Convert ORM row to API shape, minting a fresh presigned URL on read.
    The URL is never stored — always fresh so it can't go stale in the
    borrower's UI between page loads."""
    settings = get_settings()
    pdf_url: str | None = None
    pdf_download_url: str | None = None
    if req.pdf_s3_key and req.status in {"approved", "offer_accepted"}:
        pdf_url = prequal_pdf.presign_get(req.pdf_s3_key, settings=settings)
        quote = req.quote_number or f"prequal-{str(req.id)[:8]}"
        pdf_download_url = prequal_pdf.presign_get(
            req.pdf_s3_key,
            settings=settings,
            download_filename=f"Qualified-Commercial-Prequalification-{quote}.pdf",
        )
    base = PrequalRequestRead.model_validate(req).model_dump()
    base["pdf_url"] = pdf_url
    base["pdf_download_url"] = pdf_download_url
    client = req.__dict__.get("client")
    base["client_name"] = client.name if client is not None else None
    return PrequalRequestRead(**base)


async def _signer_for_actor(
    db: AsyncSession,
    actor_user_id: UUID | None,
) -> prequal_pdf.PrequalSigner | None:
    """Resolve the account identity used on a manually issued letter.

    An auto-approval has no human actor and intentionally returns ``None`` so
    the renderer uses the firm/QC letterhead. Manual approval always carries
    the acting employee's account name, email, phone and title. Their live
    signature-on-file is included when present and its hash is re-verified by
    the renderer before it is embedded.
    """
    if actor_user_id is None:
        return None
    signing_user = await db.get(User, actor_user_id)
    if signing_user is None:
        return None
    stored_signature = await stored_sigs.current_user_signature(db, actor_user_id)
    return _signer_from_account(signing_user, stored_signature)


def _signer_from_account(
    signing_user: User,
    stored_signature: Any | None,
) -> prequal_pdf.PrequalSigner:
    """Build the immutable signer snapshot used by the PDF renderer."""
    return prequal_pdf.PrequalSigner(
        name=(
            stored_signature.typed_name
            if stored_signature is not None and stored_signature.typed_name
            else signing_user.name
        )
        or signing_user.email,
        title=(
            stored_signature.title
            if stored_signature is not None and stored_signature.title
            else signing_user.title
        ),
        email=signing_user.email,
        phone=None if is_retired_phone(signing_user.phone) else signing_user.phone,
        signature_s3_key=(
            stored_signature.signature_s3_key
            if stored_signature is not None
            else None
        ),
        signature_sha256=(
            stored_signature.signature_sha256
            if stored_signature is not None
            else None
        ),
        signature_id=(str(stored_signature.id) if stored_signature is not None else None),
        signature_source=(stored_signature.source if stored_signature is not None else None),
    )


def _letter_signer_snapshot(
    signer: prequal_pdf.PrequalSigner | None,
    *,
    actor_user_id: UUID | None,
    signed_at: datetime,
) -> dict[str, Any]:
    """Build durable identity evidence for the exact issued letter.

    Approvals commonly happen before a Loan exists, so the Loan activity
    stream cannot be the only audit location. This snapshot is stored on the
    prequalification version that owns the rendered PDF.
    """
    if signer is None:
        return {
            "source": "firm_letterhead",
            "signed_at": signed_at.isoformat(),
        }
    return {
        "source": "account_signature",
        "authorization": "explicit_per_issuance",
        "user_id": str(actor_user_id) if actor_user_id else None,
        "name": signer.name,
        "title": signer.title,
        "email": signer.email,
        "phone": signer.phone,
        "signature_id": signer.signature_id,
        "signature_source": signer.signature_source,
        "signature_sha256": signer.signature_sha256,
        "signed_at": signed_at.isoformat(),
    }


def _gen_quote_number() -> str:
    """Q-prefixed 4-digit quote ID — generated when the borrower marks
    the seller's offer as accepted and we promote the prequal to a
    Loan."""
    return f"Q-{secrets.randbelow(9000) + 1000}"


def _bump_quote_suffix(quote: str | None, new_version: int) -> str | None:
    """Append (or replace) a `-v{N}` suffix on a quote number for a
    revision. Q-1042 → Q-1042-v2; Q-1042-v2 → Q-1042-v3. Returns None
    when the source had no quote yet — the revise endpoint pre-sets
    only when the source was approved (which always carries a quote)."""
    if not quote:
        return None
    base = quote
    head, sep, tail = quote.rpartition("-v")
    if sep and tail.isdigit():
        base = head
    return f"{base}-v{new_version}"


async def _spawn_loan_from_approved_request(
    request: PrequalRequest,
    db: AsyncSession,
) -> Loan:
    """Called when a prequal request flips to offer_accepted. Creates the
    actual Loan from the approved_scenario snapshot, attaches the request
    to it, and returns the new Loan. Pre-fills as much from the scenario
    as we have so the underwriter doesn't re-type values they already set."""
    # Resolve numbers — prefer approved_*, fall back to requested.
    _purchase = float(request.approved_purchase_price or request.purchase_price)
    loan_amount = float(request.approved_loan_amount or request.requested_loan_amount)
    scenario = request.approved_scenario or {}

    loan_type_enum = _loan_type_to_enum(request.loan_type)
    loan_purpose = _loan_purpose_for(request.loan_type)

    # Look up the requesting user -> client. Manual requests may carry a
    # linked client_id while requester_id still points at the operator.
    user = (
        await db.execute(
            select(User).options(selectinload(User.client)).where(User.id == request.requester_id)
        )
    ).scalar_one_or_none()
    client = user.client if user is not None and user.client is not None else None
    if client is None and request.client_id is not None:
        client = await db.get(Client, request.client_id)
    if client is None:
        raise HTTPException(
            status.HTTP_500_INTERNAL_SERVER_ERROR,
            "Cannot promote prequal — requester has no client record.",
        )

    loan = Loan(
        deal_id=_gen_deal_id(),
        client_id=client.id,
        broker_id=getattr(client, "broker_id", None),
        address=request.target_property_address,
        property_type=PropertyType.SFR,
        type=loan_type_enum,
        purpose=loan_purpose,
        # Every new funding file begins in document collection. The profile
        # readiness engine advances it when the required evidence is loaded.
        stage=LoanStage.COLLECTING_DOCS,
        amount=loan_amount,
        # Best-effort fill from scenario; numeric columns are decimals,
        # so leave them None when scenario doesn't have the field.
        ltv=scenario.get("ltv") if isinstance(scenario.get("ltv"), (int, float)) else None,
    )
    db.add(loan)
    await db.flush()
    await db.refresh(loan)

    # Kickoff doc collection — read the firm's checklist for this
    # loan type and create REQUESTED Document rows + calendar
    # reminders. /loans POST and the smart-intake path already do
    # this; the prequal → offer-accepted path was missing it, so
    # every prequal-promoted loan was landing in the pipeline with
    # zero docs. Idempotent: re-runs leave existing rows alone.
    from app.models.app_settings import AppSettings as _AppSettings
    from app.services.loan_intake_automation import kickoff_loan as _kickoff
    settings_row = (await db.execute(select(_AppSettings).limit(1))).scalar_one_or_none()
    try:
        await _kickoff(db, loan, settings_row)
    except Exception:  # noqa: BLE001
        # Don't fail the prequal-promote on a kickoff hiccup —
        # operator can re-run it manually. Log loud so we notice.
        log.exception("prequal.kickoff_failed deal_id=%s", loan.deal_id)

    # AI Deal Secretary bootstrap (alembic 0038). Same call as
    # POST /loans + POST /intake — populates ClientRequirementStatus
    # rows from the resolved playbook so the workbench is pre-filled
    # the moment a borrower marks the seller's offer accepted. Phase 2
    # also materializes any pending_assignments the agent picked in
    # Step 4 of AgentLeadModal before the loan existed.
    try:
        from app.services.ai.deal_secretary import (
            bootstrap_requirement_status_rows,
            materialize_pending_assignments,
        )
        await bootstrap_requirement_status_rows(db, loan, log_label="prequal.spawn")
        await materialize_pending_assignments(db, loan)
    except Exception:  # noqa: BLE001
        log.exception(
            "deal_secretary.bootstrap_failed (prequal.spawn) deal_id=%s",
            loan.deal_id,
        )

    log.info(
        "prequal.promoted_to_loan request_id=%s deal_id=%s amount=%s ltv=%s",
        request.id, loan.deal_id, loan_amount, loan.ltv,
    )
    return loan


def _scope_loan_for_borrower(loan: Loan, user) -> bool:
    """Borrowers and brokers can only act on loans they own/represent."""
    if user.role == Role.CLIENT and user.client:
        return loan.client_id == user.client.id
    if user.role == Role.BROKER and user.broker:
        return loan.broker_id == user.broker.id
    return user.role in {Role.SUPER_ADMIN, Role.LOAN_EXEC}


def _can_manage_prequal_queue(user) -> bool:
    return user.role in {Role.SUPER_ADMIN, Role.LOAN_EXEC, Role.BROKER}


def _can_underwrite_prequal(user) -> bool:
    return user.role in {Role.SUPER_ADMIN, Role.LOAN_EXEC}


async def _create_request(
    loan: Loan | None,
    payload: PrequalRequestCreate,
    user,
    db: AsyncSession,
) -> PrequalRequest:
    """Create a PrequalRequest. loan_id is OPTIONAL — None when this is a
    standalone request that hasn't been converted to a loan yet (which
    is the new default; loan_id is only set after offer_accepted)."""
    # F&F SOW handling: list-of-objects → JSONB. Sum into
    # total_construction so we don't have to re-compute on every read.
    sow_dump: list[dict[str, Any]] | None = None
    total_construction: float | None = None
    if payload.sow_items:
        sow_dump = [item.model_dump() for item in payload.sow_items]
        total_construction = sum(float(item.total_usd) for item in payload.sow_items)
    req = PrequalRequest(
        loan_id=loan.id if loan is not None else None,
        requester_id=user.id,
        target_property_address=payload.target_property_address,
        purchase_price=payload.purchase_price,
        requested_loan_amount=payload.requested_loan_amount,
        loan_type=payload.loan_type,
        expected_closing_date=payload.expected_closing_date,
        borrower_notes=payload.borrower_notes,
        borrower_entity=payload.borrower_entity,
        # F&F-specific (alembic 0014). Null on non-F&F products.
        arv_estimate=payload.arv_estimate,
        sow_items=sow_dump,
        total_construction=total_construction,
        status="pending",
    )
    db.add(req)
    # Activity rows must have a loan_id (NOT NULL on activity.loan_id).
    # When the prequal isn't yet attached to a loan we skip the activity
    # log on submission — the prequal_requests row itself IS the audit
    # trail. We log activity again on approve and on offer_accepted,
    # both of which DO have a loan_id by then.
    if loan is not None:
        db.add(
            Activity(
                loan_id=loan.id,
                actor_id=user.id,
                actor_label=user.role,
                kind="prequal.requested",
                summary=f"Pre-qualification requested for {payload.target_property_address}",
                payload={
                    "loan_type": payload.loan_type,
                    "purchase_price": float(payload.purchase_price),
                    "requested_loan_amount": float(payload.requested_loan_amount),
                    "expected_closing_date": (
                        payload.expected_closing_date.isoformat()
                        if payload.expected_closing_date else None
                    ),
                },
            )
        )
    await db.flush()
    await db.refresh(req)
    if user.role == Role.CLIENT and payload.email_marketing_consent:
        from app.services.email_marketing import enroll

        await enroll(
            db, email=user.email, consent=True, source="borrower_prequalification", program=payload.loan_type,
            outcome="prequalification_requested", locale=user.ui_locale or "en",
            client_id=user.client.id if user.client else None,
        )
    return req


# ── borrower endpoints ──────────────────────────────────────────────────


# NOTE: `_try_auto_approve` used to run the deterministic gate inline
# during submit, then call `_apply_approval` (PDF render + flush) on
# the same async session. That coupled submit's response time to a
# blocking WeasyPrint render and, on the not-auto-approve branch,
# left the session in an expired-attribute state that crashed the
# Pydantic response serializer (MissingGreenlet on model_validate).
#
# Auto-approval is now a deferred AI evaluation:
#   1. submit_prequal_* creates the row in `status=pending`,
#      returns immediately. No PDF, no LTV math, no flush of
#      derived fields.
#   2. The scheduler job `job_evaluate_pending_prequals` (every
#      ~2 min) picks up `pending` requests, runs the deterministic
#      check + (future) LLM sanity layer. If clean, calls
#      `_apply_approval` with actor_label='ai'. If not, stamps
#      admin_notes with the blocker reasons so the admin queue
#      surfaces them.
#
# The borrower's mobile/desktop UI shows "Under review" until the
# evaluator ticks. Polling /me/prequal-requests catches the status
# flip when it lands.


@router.post(
    "/loans/{loan_id}/prequal-requests",
    response_model=PrequalRequestRead,
    status_code=status.HTTP_201_CREATED,
)
async def submit_prequal_for_loan(
    loan_id: UUID,
    payload: PrequalRequestCreate,
    user: CurrentUser,
    db: AsyncSession = Depends(get_db),
) -> PrequalRequestRead:
    """Borrower submits a pre-qual request against an existing loan.
    Auto-approval (Phase 5) runs after creation — request flips to
    `approved` immediately when the math is clean."""
    loan = await db.get(Loan, loan_id)
    if loan is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Loan not found")
    if not _scope_loan_for_borrower(loan, user):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Cannot submit for this loan")
    req = await _create_request(loan, payload, user, db)
    # Auto-approval (deterministic gate + future LLM sanity check) runs
    # asynchronously via the scheduler — see app/services/prequal_evaluator.py
    # and scheduler.job_evaluate_pending_prequals. Submit returns fast;
    # the borrower sees `status=pending` and the request flips to
    # approved (or stays pending with blocker reasons) within ~2 min.
    return _to_read(req)


@router.post(
    "/prequal-requests",
    response_model=PrequalRequestRead,
    status_code=status.HTTP_201_CREATED,
)
async def submit_prequal_spawn(
    payload: PrequalRequestStartCreate,
    user: CurrentUser,
    db: AsyncSession = Depends(get_db),
) -> PrequalRequestRead:
    """Borrower submits a standalone pre-qual request — NO loan record is
    created at this stage. Under the new lifecycle a Loan is only spawned
    after the borrower marks the seller's offer as accepted (see
    /me/prequal-requests/{id}/accept-offer).

    Auto-approval (Phase 5) runs after creation — request flips to
    `approved` immediately when the math is clean (FICO floor, LTV
    cap, tier check, loan ceiling all pass)."""
    if user.role != Role.CLIENT or user.client is None:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Client account required")
    req = await _create_request(None, payload, user, db)
    # Auto-approval runs in the background scheduler tick, not inline —
    # see submit_prequal_for_loan note above.
    return _to_read(req)


@router.get("/loans/{loan_id}/prequal-requests", response_model=list[PrequalRequestRead])
async def list_loan_prequal_requests(
    loan_id: UUID,
    user: CurrentUser,
    db: AsyncSession = Depends(get_db),
) -> list[PrequalRequestRead]:
    loan = await db.get(Loan, loan_id)
    if loan is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Loan not found")
    if not _scope_loan_for_borrower(loan, user):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Cannot view requests for this loan")
    rows = (
        await db.execute(
            select(PrequalRequest)
            .where(PrequalRequest.loan_id == loan_id)
            .order_by(PrequalRequest.created_at.desc())
        )
    ).scalars().all()
    return [_to_read(r) for r in rows]


@router.get("/me/prequal-requests", response_model=list[PrequalRequestRead])
async def list_my_prequal_requests(
    user: CurrentUser,
    db: AsyncSession = Depends(get_db),
) -> list[PrequalRequestRead]:
    """Borrower's own list across all their loans. Drives the badges in the
    simulator's My Loans tab."""
    rows = (
        await db.execute(
            select(PrequalRequest)
            .where(PrequalRequest.requester_id == user.id)
            .order_by(PrequalRequest.created_at.desc())
        )
    ).scalars().all()
    return [_to_read(r) for r in rows]


# ── admin endpoints ─────────────────────────────────────────────────────


class AdminManualCreditOverride(BaseModel):
    fico: int = Field(ge=300, le=850)
    property_count: int = Field(ge=0)
    has_year_of_ownership: bool


class AdminPrequalCreate(PrequalRequestCreate):
    """Broker or funding operator manually creates a prequal on behalf
    of a borrower. Mandatory client_id; optional manual_credit_override
    so the LTV math has FICO + portfolio context when no real
    CreditSummary exists yet."""
    client_id: UUID
    manual_credit_override: AdminManualCreditOverride | None = None


@router.post(
    "/admin/prequal-requests",
    response_model=PrequalRequestRead,
    status_code=status.HTTP_201_CREATED,
)
async def admin_create_manual_prequal(
    payload: AdminPrequalCreate,
    user: CurrentUser,
    db: AsyncSession = Depends(get_db),
) -> PrequalRequestRead:
    """Manual prequalification creation for brokers and funding operators. Lands as
    `pending` and is picked up by the existing PrequalReviewModal
    approve / decline flow.

    Why this exists: the borrower-facing POST /prequal-requests
    requires user.client. Brokers/operators acting on a borrower's behalf can't
    use that path because the prequal needs to be parented to the
    Client row, not the operator. This endpoint stamps client_id
    explicitly and stashes manual_credit_override JSONB the approve
    path reads when no real CreditSummary is on file."""
    if not _can_manage_prequal_queue(user):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Operator role required")

    # Confirm the client exists.
    client = await db.get(Client, payload.client_id)
    if client is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Client not found")
    if user.role == Role.BROKER:
        if user.broker is None or client.broker_id != user.broker.id:
            raise HTTPException(status.HTTP_403_FORBIDDEN, "Cannot create prequal for this client")

    # Build via _create_request (loan is None — the manual flow doesn't
    # spawn a Loan up front; one is created on offer-accepted just like
    # the borrower path).
    req = await _create_request(None, payload, user, db)

    # Stamp the manual-flow fields the borrower path doesn't carry.
    req.client_id = payload.client_id
    if client.user_id is not None:
        req.requester_id = client.user_id
    if payload.manual_credit_override is not None:
        req.manual_credit_override = payload.manual_credit_override.model_dump()
    await db.flush()
    await db.refresh(req)
    return _to_read(req)


@router.get("/admin/prequal-requests", response_model=list[PrequalRequestRead])
async def list_admin_prequal_queue(
    user: CurrentUser,
    db: AsyncSession = Depends(get_db),
    status_filter: str | None = Query(None, alias="status"),
) -> list[PrequalRequestRead]:
    """Firm-wide queue. Default sort: PENDING first, then by closing date
    (NULLS-last) so urgent ones float to the top."""
    if not _can_manage_prequal_queue(user):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Operator role required")
    stmt = select(PrequalRequest).options(selectinload(PrequalRequest.loan), selectinload(PrequalRequest.client))
    if user.role == Role.BROKER:
        if user.broker is None:
            raise HTTPException(status.HTTP_403_FORBIDDEN, "Broker profile required")
        broker_client_ids = select(Client.id).where(Client.broker_id == user.broker.id)
        broker_loan_ids = select(Loan.id).where(Loan.broker_id == user.broker.id)
        stmt = stmt.where(
            or_(
                PrequalRequest.client_id.in_(broker_client_ids),
                PrequalRequest.loan_id.in_(broker_loan_ids),
                PrequalRequest.requester_id == user.id,
            )
        )
    if status_filter in {"pending", "approved", "rejected"}:
        stmt = stmt.where(PrequalRequest.status == status_filter)
    # Pending floats first; within a status group, oldest-closing-first
    # so the rush deals get attention.
    stmt = stmt.order_by(
        # pending first via a CASE expression keyed off status
        # (simpler than re-sorting in Python)
        PrequalRequest.status.asc(),  # 'approved' < 'pending' < 'rejected' alphabetically — fix below
        PrequalRequest.expected_closing_date.asc().nullslast(),
        PrequalRequest.created_at.desc(),
    )
    rows = (await db.execute(stmt)).scalars().all()
    # Stable Python-side sort to put pending on top regardless of alpha.
    rows = sorted(rows, key=lambda r: {"pending": 0, "approved": 1, "rejected": 2}.get(r.status, 9))
    return [_to_read(r) for r in rows]


async def _apply_approval(
    db: AsyncSession,
    req: PrequalRequest,
    payload: PrequalRequestApprove,
    *,
    actor_user_id: UUID | None,
    actor_label: str,
) -> PrequalRequest:
    """Core approve path. Used by both the manual route handler
    (operator-driven, with their user_id as actor) and the
    auto-approve hook (system-driven, actor_label='ai').

    Validates LTV, snapshots numbers + scenario, generates Q-XXXX,
    renders + uploads PDF, emits the closing calendar event, logs an
    Activity row. Idempotent on re-approval — the same request can
    be re-approved with new numbers.

    Raises HTTPException on validation failure (LTV cap, unknown
    loan type, etc.). Caller is responsible for higher-level gates
    (auth, status). Returns the updated PrequalRequest."""

    if actor_user_id is not None and not payload.signature_consent:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail={
                "code": "signature_consent_required",
                "message": (
                    "Confirm that your saved signature and account contact information "
                    "may be applied to this pre-qualification letter."
                ),
            },
        )

    # LTV cap enforcement against the matrix.
    cap = LTV_CAPS.get(req.loan_type)
    if cap is None:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, f"Unknown loan_type: {req.loan_type}")
    if payload.approved_purchase_price <= 0:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            detail={"code": "invalid_input", "message": "Approved purchase price must be > 0."},
        )
    # F&F is sized against the after-repair value (LTARV), not the
    # as-is BRV. A $300K loan on an $85K BRV with a $450K ARV is a
    # normal F&F deal at 67% LTARV — the old loan/BRV math threw 352%
    # and rejected every realistic submission.
    if req.loan_type == "fix_flip":
        arv = payload.approved_arv or req.approved_arv or req.arv_estimate
        if not arv or float(arv) <= 0:
            raise HTTPException(
                status.HTTP_400_BAD_REQUEST,
                detail={
                    "code": "missing_arv",
                    "message": "F&F approval requires an ARV. Add it in the Scope of Work card.",
                },
            )
        ltv_basis = float(arv)
        ltv_label = "LTARV"
    else:
        ltv_basis = float(payload.approved_purchase_price)
        ltv_label = "LTV"
    ltv = payload.approved_loan_amount / ltv_basis
    if ltv > cap + 1e-6:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            detail={
                "code": "ltv_exceeded",
                "message": (
                    f"Approved {ltv_label} is {ltv * 100:.1f}% but the {req.loan_type.upper()} "
                    f"matrix caps at {cap * 100:.0f}%. Lower the approved loan amount."
                ),
            },
        )

    # Snapshot the approved figures + scenario + reviewer + qualification#.
    req.approved_purchase_price = payload.approved_purchase_price
    req.approved_loan_amount = payload.approved_loan_amount
    # Strip a stale "[Auto-approval declined]" preamble if the operator
    # didn't manually edit the notes — those were written by the cron's
    # earlier rejection pass and are confusing on an approved letter.
    incoming_notes = (payload.admin_notes or "").strip()
    if incoming_notes.startswith("[Auto-approval declined]"):
        incoming_notes = ""
    req.admin_notes = incoming_notes or None
    req.approved_scenario = payload.approved_scenario
    # F&F-specific approved overrides. Admin can rewrite ARV and the
    # SOW line items independently of what the borrower submitted —
    # see app/routers/prequal_admin / desktop review modal Phase 7
    # follow-up.
    if payload.approved_arv is not None:
        req.approved_arv = payload.approved_arv
    if payload.approved_sow_items is not None:
        req.sow_items = [item.model_dump() for item in payload.approved_sow_items]
        # Recompute total_construction from the approved list so the
        # invariant (sum == stored total) holds.
        req.total_construction = sum(
            float(item.total_usd) for item in payload.approved_sow_items
        )
    if payload.approved_total_construction is not None:
        # Explicit override beats the SOW-sum derivation. Admin can
        # bake a contingency into the construction total without
        # touching the line items.
        req.approved_total_construction = payload.approved_total_construction
    # Admin may have corrected the LLC / entity name (e.g. borrower
    # submitted "TBD" originally and now has it). Override only when the
    # admin actually supplied a value — None means "leave whatever the
    # borrower submitted".
    if payload.borrower_entity is not None:
        req.borrower_entity = payload.borrower_entity
    # Don't downgrade a forward-state status. If the borrower already
    # marked the seller's offer as accepted, the prequal lives in
    # offer_accepted and editing the letter shouldn't bounce it back to
    # approved (which would un-link the spawned Loan from a UX
    # perspective and re-prompt the borrower to confirm acceptance).
    if req.status == "pending":
        req.status = "approved"
    req.reviewed_by = actor_user_id
    req.reviewed_at = datetime.now(UTC)
    # Generate the qualification # (Q-XXXX) on first approval. Re-approval
    # keeps the same number so the borrower's downloaded letter stays
    # consistent across edits.
    if not req.quote_number:
        req.quote_number = _gen_quote_number()
    await db.flush()

    # Render + upload the PDF. Under the new lifecycle the prequal
    # doesn't have a loan_id at approve time — that comes later, on
    # offer-accepted. render_letter handles both cases.
    settings = get_settings()
    loan = None
    if req.loan_id is not None:
        # Eager-load broker + broker.user so render_letter can read
        # the agent's letterhead JSONB and User.name without a
        # MissingGreenlet on the async session.
        loan = (
            await db.execute(
                select(Loan)
                .options(selectinload(Loan.broker).selectinload(Broker.user))
                .where(Loan.id == req.loan_id)
            )
        ).scalar_one_or_none()
    # Load the firm-letterhead settings once; render_letter uses
    # officer_name / office_address / signature image from this row.
    settings_row = (await db.execute(select(AppSettings).limit(1))).scalar_one_or_none()
    # Pre-fetch the requester's individual legal name so the letter
    # can fall back to "Jane Doe and/or Assignee LLC (TBD)" when no
    # entity has been typed in. Pre-loan we have no loan.client to
    # follow; threading the name explicitly is the cleanest path.
    requester = (
        await db.execute(
            select(User).options(selectinload(User.client)).where(User.id == req.requester_id)
        )
    ).scalar_one_or_none()
    fallback_individual_name = (
        requester.client.name if requester and requester.client else None
    )
    signer = await _signer_for_actor(db, actor_user_id)
    signer_snapshot = _letter_signer_snapshot(
        signer,
        actor_user_id=actor_user_id,
        signed_at=req.reviewed_at,
    )
    approved_scenario = dict(req.approved_scenario or {})
    approved_scenario["_issued_letter_signer"] = signer_snapshot
    req.approved_scenario = approved_scenario
    await db.flush()
    # WeasyPrint + S3 upload are blocking calls (5–15s on rich
    # templates). Running them inline on the async event loop pegs the
    # worker AND, under auto-approval, can push the request past the
    # upstream proxy's 30s timeout — the borrower sees a 502.
    # asyncio.to_thread shoves the blocking work into the default
    # threadpool so the event loop stays responsive.
    try:
        s3_key = await asyncio.to_thread(
            prequal_pdf.render_letter,
            req,
            loan,
            settings=settings,
            expiration_days=payload.expiration_days,
            quote_number=req.quote_number,
            settings_row=settings_row,
            fallback_individual_name=fallback_individual_name,
            signer=signer,
        )
    except Exception as exc:  # noqa: BLE001
        log.exception("prequal_pdf render/upload failed for request %s", req.id)
        # Auto-approval (actor_label='ai') should NEVER block the
        # borrower's submit — the prequal row is already saved as
        # `approved`. Mark the PDF as missing and let the admin regen
        # on the queue. Manual approval (operator click) still 503s so
        # the operator can retry the action explicitly.
        if actor_label == "ai":
            req.pdf_s3_key = None
            req.admin_notes = (req.admin_notes or "") + "\n\n[PDF render deferred — admin regen needed]"
            await db.flush()
            await db.refresh(req)
            return req
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            "Approval saved but PDF rendering failed. Re-click Approve to retry.",
        ) from exc

    req.pdf_s3_key = s3_key
    await db.flush()

    # Emit / refresh the prequal closing milestone on the calendar.
    # Idempotent — re-approval just updates the existing row's
    # title / starts_at if expected_closing_date moved.
    await calendar_emitter.emit_for_prequal_approval(db, req)

    # Phase 6 — flag the parent loan (when present) for a Living Loan
    # File refresh. Pre-loan prequals don't have a loan_id yet, but
    # mark_loan_dirty handles None gracefully.
    if loan is not None:
        await mark_loan_dirty(db, loan.id)

    # Activity log lives on the loan (NOT NULL FK). Skip when no loan
    # is attached yet — the prequal_requests row is the audit until the
    # borrower accepts and we spawn one.
    activity_kind = "prequal.auto_approved" if actor_label == "ai" else "prequal.approved"
    if loan is not None:
        db.add(
            Activity(
                loan_id=loan.id,
                actor_id=actor_user_id,
                actor_label=actor_label,
                kind=activity_kind,
                summary=f"Pre-qualification approved at {ltv * 100:.0f}% LTV — {req.target_property_address}",
                payload={
                    "request_id": str(req.id),
                    "quote_number": req.quote_number,
                    "s3_key": s3_key,
                    "approved_purchase_price": float(req.approved_purchase_price),
                    "approved_loan_amount": float(req.approved_loan_amount),
                    "ltv": round(ltv, 4),
                    "loan_type": req.loan_type,
                    "admin_notes": req.admin_notes,
                    "approved_scenario": req.approved_scenario,
                    "auto_approved": actor_label == "ai",
                    "letter_signer": signer_snapshot,
                },
            )
        )
    await db.flush()
    await db.refresh(req)
    return req


@router.put(
    "/admin/prequal-requests/{request_id}/approve",
    response_model=PrequalRequestRead,
)
async def approve_prequal_request(
    request_id: UUID,
    payload: PrequalRequestApprove,
    user: CurrentUser,
    db: AsyncSession = Depends(get_db),
) -> PrequalRequestRead:
    """Manual operator approval. Auto-approval (system-driven, when
    the math is clean at submit time) goes through `_apply_approval`
    directly from `submit_prequal_*` handlers — see Phase 5."""
    if not _can_underwrite_prequal(user):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Underwriter role required")

    req = await db.get(PrequalRequest, request_id)
    if req is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Request not found")
    # Allowed statuses for re-issue:
    #   pending        — first approval, status flips to approved
    #   approved       — re-approval (admin tweaked numbers), letter regenerates
    #   offer_accepted — borrower already accepted; admin still wants to
    #                    correct the letter. Status stays as is, the
    #                    spawned Loan is left untouched (its values were
    #                    pre-filled from the original approved_scenario;
    #                    the operator updates the loan separately if it
    #                    needs to track new numbers).
    if req.status not in {"pending", "approved", "offer_accepted"}:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            f"Request is {req.status}; cannot approve. Submit a new request instead.",
        )

    actor_label = user.role.value if hasattr(user.role, "value") else str(user.role)
    req = await _apply_approval(
        db, req, payload,
        actor_user_id=user.id,
        actor_label=actor_label,
    )
    return _to_read(req)


@router.post(
    "/admin/prequal-requests/{request_id}/revise",
    response_model=PrequalRequestRead,
    status_code=status.HTTP_201_CREATED,
)
async def revise_prequal_request(
    request_id: UUID,
    payload: PrequalRequestApprove,
    user: CurrentUser,
    db: AsyncSession = Depends(get_db),
) -> PrequalRequestRead:
    """Create an Updated Version of an approved prequal.

    Spawns a new prequal_requests row carrying the operator's adjusted
    approval figures (typical use: market shift raised the offer, or a
    client called in asking for a higher amount). The new row is linked
    back to the source via parent_prequal_request_id and the source's
    superseded_by_id is set to the new row — the chain is navigable in
    both directions. quote_number inherits the source's value with a
    -v{N} suffix (Q-1042 → Q-1042-v2 → Q-1042-v3).

    Only `approved` requests with no pre-existing successor may be
    revised. Borrower-already-acted statuses (offer_accepted /
    offer_declined / rejected) are deliberately excluded — those need
    their own flows (spawned-Loan update on accept; brand-new request
    otherwise) and are out of scope for this endpoint."""
    if not _can_underwrite_prequal(user):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Underwriter role required")

    source = await db.get(PrequalRequest, request_id)
    if source is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Request not found")
    if source.status != "approved":
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            detail={
                "code": "not_revisable",
                "message": (
                    f"Cannot revise a prequal in status '{source.status}'. "
                    "Only approved prequals (no borrower action yet) can be revised."
                ),
            },
        )
    if source.superseded_by_id is not None:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            detail={
                "code": "already_superseded",
                "message": "This prequal already has a newer version. Open the latest version and revise from there.",
            },
        )

    new_version_num = source.version_num + 1
    new_quote = _bump_quote_suffix(source.quote_number, new_version_num)

    # Spawn the new row with identity fields copied from the source.
    # Approval-side fields (approved_purchase_price, approved_loan_amount,
    # approved_scenario, approved_arv, etc.) will be written by
    # _apply_approval from the operator's payload. status starts as
    # 'pending' so _apply_approval's "if pending → approved" flip runs
    # cleanly and we share the exact same code path as a first-time
    # approval (LTV cap, PDF render, activity log).
    new_req = PrequalRequest(
        loan_id=source.loan_id,
        requester_id=source.requester_id,
        client_id=source.client_id,
        manual_credit_override=source.manual_credit_override,
        target_property_address=source.target_property_address,
        purchase_price=source.purchase_price,
        requested_loan_amount=source.requested_loan_amount,
        loan_type=source.loan_type,
        expected_closing_date=source.expected_closing_date,
        borrower_notes=source.borrower_notes,
        borrower_entity=source.borrower_entity,
        arv_estimate=source.arv_estimate,
        sow_items=source.sow_items,
        total_construction=source.total_construction,
        status="pending",
        parent_prequal_request_id=source.id,
        version_num=new_version_num,
        # Pre-set the quote so _apply_approval doesn't mint a fresh one.
        quote_number=new_quote,
    )
    db.add(new_req)
    await db.flush()

    actor_label = user.role.value if hasattr(user.role, "value") else str(user.role)
    # If LTV fails or PDF render fails, _apply_approval raises — get_db
    # rolls back the session and the new row is discarded. The source
    # row stays untouched (we haven't written to it yet).
    new_req = await _apply_approval(
        db, new_req, payload,
        actor_user_id=user.id,
        actor_label=actor_label,
    )

    # Approval succeeded — link the chain forward and log the revision.
    source.superseded_by_id = new_req.id
    if new_req.loan_id is not None:
        db.add(
            Activity(
                loan_id=new_req.loan_id,
                actor_id=user.id,
                actor_label=actor_label,
                kind="prequal.revised",
                summary=(
                    f"Pre-qualification revised — {source.quote_number} → "
                    f"{new_req.quote_number} ({source.target_property_address})"
                ),
                payload={
                    "parent_request_id": str(source.id),
                    "new_request_id": str(new_req.id),
                    "old_quote_number": source.quote_number,
                    "new_quote_number": new_req.quote_number,
                    "old_approved_loan_amount": (
                        float(source.approved_loan_amount)
                        if source.approved_loan_amount is not None
                        else None
                    ),
                    "new_approved_loan_amount": float(new_req.approved_loan_amount),
                    "old_approved_purchase_price": (
                        float(source.approved_purchase_price)
                        if source.approved_purchase_price is not None
                        else None
                    ),
                    "new_approved_purchase_price": float(new_req.approved_purchase_price),
                    "version_num": new_req.version_num,
                },
            )
        )
    await db.flush()
    await db.refresh(new_req)
    return _to_read(new_req)


@router.put(
    "/admin/prequal-requests/{request_id}/reject",
    response_model=PrequalRequestRead,
)
async def reject_prequal_request(
    request_id: UUID,
    payload: PrequalRequestReject,
    user: CurrentUser,
    db: AsyncSession = Depends(get_db),
) -> PrequalRequestRead:
    if not _can_underwrite_prequal(user):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Underwriter role required")

    req = await db.get(PrequalRequest, request_id)
    if req is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Request not found")
    if req.status not in {"pending", "rejected"}:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            f"Request is {req.status}; cannot reject.",
        )

    req.status = "rejected"
    req.admin_notes = payload.admin_notes
    req.reviewed_by = user.id
    req.reviewed_at = datetime.now(UTC)
    await db.flush()

    # Activity log only when a loan is attached. Pre-loan rejections
    # are audited via the prequal_requests row itself.
    if req.loan_id is not None:
        db.add(
            Activity(
                loan_id=req.loan_id,
                actor_id=user.id,
                actor_label=user.role,
                kind="prequal.rejected",
                summary=f"Pre-qualification rejected — {req.target_property_address}",
                payload={
                    "request_id": str(req.id),
                    "admin_notes": req.admin_notes,
                    "loan_type": req.loan_type,
                },
            )
        )
    await db.flush()
    await db.refresh(req)
    return _to_read(req)


# ── borrower offer-outcome endpoints ────────────────────────────────────
#
# Once approved, the borrower hands the letter to the seller. The seller
# either accepts the offer (we create a Loan + quote#) or declines (the
# prequal closes without a loan). The borrower reports back through these
# endpoints; super-admin can do it on the borrower's behalf.


async def _load_request_for_outcome(
    request_id: UUID, user, db: AsyncSession
) -> PrequalRequest:
    req = await db.get(PrequalRequest, request_id)
    if req is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Request not found")
    # Borrower can only act on their own; underwriting roles on any.
    if user.role == Role.CLIENT and req.requester_id != user.id:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Cannot act on this request")
    if not (user.role == Role.CLIENT or _can_underwrite_prequal(user)):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Not authorized")
    if req.status != "approved":
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            f"Request is {req.status}; only approved requests can be marked accepted/declined.",
        )
    # Block acceptance/decline on a superseded letter. The operator has
    # since issued an Updated Version with new terms — the borrower must
    # act on the current (chain-head) version, not the stale one. Without
    # this guard, a borrower whose UI hasn't refetched yet could lock in
    # the old loan amount.
    if req.superseded_by_id is not None:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            detail={
                "code": "superseded",
                "message": (
                    "An updated version of this pre-qualification has been issued. "
                    "Reload to see the latest terms before accepting or declining."
                ),
            },
        )
    return req


@router.put(
    "/me/prequal-requests/{request_id}/accept-offer",
    response_model=PrequalRequestRead,
)
async def borrower_accept_offer(
    request_id: UUID,
    payload: PrequalSellerOutcome,
    user: CurrentUser,
    db: AsyncSession = Depends(get_db),
) -> PrequalRequestRead:
    """Borrower confirms the seller accepted their offer. This is the
    moment we promote the prequal into a real Loan record in the
    pipeline, mint a Q-XXXX number on the loan, and surface it to ops."""
    req = await _load_request_for_outcome(request_id, user, db)

    loan = await _spawn_loan_from_approved_request(req, db)
    req.loan_id = loan.id
    req.status = "offer_accepted"
    if not req.quote_number:
        req.quote_number = _gen_quote_number()
    await db.flush()

    db.add(
        Activity(
            loan_id=loan.id,
            actor_id=user.id,
            actor_label=user.role,
            kind="prequal.offer_accepted",
            summary=(
                f"Seller accepted offer — Loan {loan.deal_id} created from prequal "
                f"{req.quote_number} at {req.target_property_address}"
            ),
            payload={
                "request_id": str(req.id),
                "quote_number": req.quote_number,
                "deal_id": loan.deal_id,
                "approved_purchase_price": float(req.approved_purchase_price or 0),
                "approved_loan_amount": float(req.approved_loan_amount or 0),
                "note": payload.note,
            },
        )
    )
    await db.flush()
    await db.refresh(req)
    return _to_read(req)


@router.put(
    "/me/prequal-requests/{request_id}/decline-offer",
    response_model=PrequalRequestRead,
)
async def borrower_decline_offer(
    request_id: UUID,
    payload: PrequalSellerOutcome,
    user: CurrentUser,
    db: AsyncSession = Depends(get_db),
) -> PrequalRequestRead:
    """Borrower reports the seller declined / they walked away. The
    prequal closes; no loan is ever created from this request. Borrower
    can submit a new prequal for a different property."""
    req = await _load_request_for_outcome(request_id, user, db)
    req.status = "offer_declined"
    await db.flush()
    # Pre-loan, no Activity log target — the prequal_requests row IS the
    # audit trail. Just refresh and return.
    await db.refresh(req)
    return _to_read(req)
