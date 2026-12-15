"""Reconcile a saved UCC report with Financials. Never place an order or mutate a receipt."""

import hashlib
import re
from collections import Counter
from datetime import UTC, datetime
from uuid import UUID

from fastapi import HTTPException
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.enums import Role
from app.models.application_profile import ApplicationProfile
from app.models.middesk_ucc_tracking import MiddeskUccRevision
from app.models.middesk_verify import MiddeskVerifyRun
from app.models.public_underwriting_intake import PublicUnderwritingIntake
from app.schemas.middesk_ucc_tracking import (
    UccDebt,
    UccPlannedLoan,
    UccTrackedFiling,
    UccTrackingRead,
    UccTrackingWrite,
)
from app.schemas.middesk_verify_research import VerifyUccFiling, VerifyUccRead
from app.services import (
    application_profiles,
    financial_cockpit,
    financing_plan,
    funding_programs,
    middesk_verify,
)
from app.services.financial_workspace import lock_financial_profile

_MCA_LANGUAGE = re.compile(
    r"\b(?:merchant cash advances?|mca|(?:purchase|sale) of future (?:receivables|receipts)|"
    r"purchased future (?:receivables|receipts))\b",
    re.IGNORECASE,
)
_DEFAULT = {
    "debt_ids": [],
    "release_status": "review",
    "release_evidence": None,
    "mca_override": "auto",
}
_CONFLICT = "The filing or its links changed. Reload the UCC report before saving."


async def _profile(db, profile_id, user, *, lock):
    profile = await application_profiles.load_profile(db, profile_id, user)
    if lock:
        # Same order as debt and financing-plan saves, including first-time links.
        await lock_financial_profile(db, profile)
        await db.refresh(profile)
    blocked = await middesk_verify.access_block(
        db, profile, admin=user.role == Role.SUPER_ADMIN, lock=lock
    )
    if blocked:
        raise HTTPException(404, "UCC tracking is unavailable for this file.")
    if profile.intake_id:
        active = select(PublicUnderwritingIntake.id).where(
            PublicUnderwritingIntake.id == profile.intake_id,
            PublicUnderwritingIntake.archived_at.is_(None),
            PublicUnderwritingIntake.delete_requested_at.is_(None),
        )
        if not await db.scalar(active.with_for_update() if lock else active):
            raise HTTPException(404, "UCC tracking is unavailable for this file.")
    return profile


async def _plan(
    db: AsyncSession, profile: ApplicationProfile
) -> tuple[list[UccPlannedLoan], set[str]]:
    revision, state = await financing_plan._latest(db, profile)
    if not revision:
        return [], set((profile.financial_plan or {}).get("retire") or [])
    settings = await funding_programs.new_loan_ucc_by_program(db)
    loans = []
    retire = set()
    for loan in state.loans.values():
        decision = state.decisions.get(loan.id)
        if not loan.included or (
            decision
            and (
                decision.closing == "lost"
                or "declined" in (decision.desk, decision.lender, decision.client)
            )
        ):
            continue
        loans.append(
            UccPlannedLoan(
                id=loan.id,
                name=loan.name,
                program_key=loan.program_key,
                new_loan_ucc=settings.get(loan.program_key),
            )
        )
        retire.update(loan.debt_ids)
    return loans, retire


async def _debts(db, profile, retire: set[str]) -> list[UccDebt]:
    # Use the same accepted/legacy projection as the payoff selector. Its broader
    # MCA *estimate* includes weekly payments. Only use explicit categories here.
    debt = (await financial_cockpit.load_cockpit(db, profile))["debt"]
    # Accepted statements can carry a foreign or unconfirmed currency. The
    # tracking panel displays USD only, so keep those links without dollar figures.
    usd = debt["service"].get("currency", "USD") == "USD"
    categories = {f"row:{row['id']}": row.get("category") for row in debt["rows"] if row.get("id")}
    ids = Counter(item["id"] for item in debt["obligations"])
    return [
        UccDebt(
            id=item["id"],
            lender=item["lender"],
            balance=item["balance"] if usd else None,
            payoff=item["payoff"] if usd else None,
            monthly=item["monthly"] if usd else None,
            is_mca=categories[item["id"]]
            in {"mca", "merchant_cash_advance", "merchant cash advance", "cash_advance"},
            planned_payoff=item["id"] in retire,
        )
        for item in debt["obligations"]
        if item["id"] in categories and ids[item["id"]] == 1
    ]


def _key(run_id: UUID, filing: VerifyUccFiling) -> str | None:
    # Do not key by position, reported status, creditor or collateral. All can
    # change when Middesk refreshes a filing. Never guess a missing jurisdiction.
    number = (filing.filing_number or "").strip().upper()
    state = (filing.state or "").strip().upper()
    if not re.fullmatch("[A-Z]{2}", state) or not number:
        return None
    return hashlib.sha256(f"{run_id}:{state}:{number}".encode()).hexdigest()


def _mca(filing: VerifyUccFiling, tracking: dict, debts: list[UccDebt]):
    if tracking["mca_override"] == "yes":
        return "confirmed", "Marked as an MCA by underwriting."
    if tracking["mca_override"] == "no":
        return "excluded", "Underwriting ruled out an MCA."
    if any(d.is_mca and d.id in tracking["debt_ids"] for d in debts):
        return "possible", "Linked to a debt classified as an MCA on this file."
    for text in (filing.collateral, filing.collateral_type):
        if text and _MCA_LANGUAGE.search(re.sub(r"[\s_-]+", " ", text)):
            return "possible", "The collateral mentions an MCA or a purchase of future receipts."
    # Only exact creditor names on an explicitly categorized, unique obligation.
    # Never classify an agent, a common word like 'funding', or a fuzzy match.
    for party in filing.secured_parties:
        key = party.strip().casefold()
        if not key or re.search(
            r"\b(representative|agent|corporation service company|c t corporation system)\b", key
        ):
            continue
        matches = [d for d in debts if d.lender.strip().casefold() == key]
        if len(matches) == 1 and matches[0].is_mca:
            return "possible", "A secured party matches the lender on an MCA debt. Verify the link."
    return "unknown", None


async def _latest_by_key(db, run_id):
    rev = MiddeskUccRevision
    latest = (
        select(rev.filing_key, func.max(rev.revision).label("version"))
        .where(rev.run_id == run_id)
        .group_by(rev.filing_key)
        .subquery()
    )
    query = (
        select(rev)
        .join(latest, (rev.filing_key == latest.c.filing_key) & (rev.revision == latest.c.version))
        .where(rev.run_id == run_id)
        .order_by(rev.filing_key)
    )
    return {item.filing_key: item for item in await db.scalars(query)}


def _row(filing, key, previous, debts, *, current):
    tracking = previous.snapshot["tracking"] if previous else _DEFAULT
    signal, reason = _mca(filing, tracking, debts)
    return UccTrackedFiling(
        filing_key=key,
        filing_number=filing.filing_number,
        state=filing.state,
        filing_date=filing.filing_date,
        status=filing.status,
        secured_parties=filing.secured_parties,
        current=current,
        revision=previous.revision if previous else 0,
        updated_at=previous.recorded_at if previous else None,
        mca_signal=signal,
        mca_reason=reason,
        **tracking,
    )


async def _load(db, profile, *, lock):
    query = select(MiddeskVerifyRun).where(MiddeskVerifyRun.profile_id == profile.id)
    run = await db.scalar(
        query.with_for_update().execution_options(populate_existing=True) if lock else query
    )
    loans, retire = await _plan(db, profile)
    result = UccTrackingRead(run_id=None, debts=[], filings=[], planned_loans=loans)
    if not run or not run.provider_business_id:
        return result, {}
    saved = await _latest_by_key(db, run.id)
    ucc = (run.research or {}).get("ucc") or {}
    filings = VerifyUccRead.model_validate(ucc).filings if ucc.get("status") == "complete" else []
    if not filings and not saved:
        return result, {}
    result.run_id = run.id
    result.debts = await _debts(db, profile, retire)
    keyed = [(_key(run.id, filing), filing) for filing in filings]
    counts = Counter(key for key, _ in keyed)
    editable = {}
    for key, filing in keyed:
        if not key or counts[key] > 1:
            key = None
        else:
            editable[key] = (len(result.filings), filing)
        result.filings.append(_row(filing, key, saved.pop(key, None), result.debts, current=True))
    # A missing filing is not evidence of release. Preserve its last desk review.
    for key, previous in saved.items():
        prior = VerifyUccFiling.model_validate(previous.snapshot["filing"])
        result.filings.append(_row(prior, key, previous, result.debts, current=False))
    return result, editable


async def read(db, profile_id, user) -> UccTrackingRead:
    profile = await _profile(db, profile_id, user, lock=False)
    result, _ = await _load(db, profile, lock=False)
    return result


async def save(db, profile_id, user, filing_key, payload: UccTrackingWrite) -> UccTrackingRead:
    profile = await _profile(db, profile_id, user, lock=True)
    result, editable = await _load(db, profile, lock=True)
    if result.run_id != payload.run_id or filing_key not in editable:
        raise HTTPException(409, _CONFLICT)
    index, filing = editable[filing_key]
    prior = result.filings[index]
    if prior.revision != payload.revision:
        raise HTTPException(409, _CONFLICT)
    # A previously linked obligation may have left the schedule. It can stay
    # linked for history or be deliberately removed, never newly attached.
    if set(payload.debt_ids) - set(prior.debt_ids) - {d.id for d in result.debts}:
        raise HTTPException(409, "A selected debt is unavailable. Reload the debt schedule.")
    row = MiddeskUccRevision(
        run_id=result.run_id,
        filing_key=filing_key,
        revision=prior.revision + 1,
        recorded_by=user.id,
        recorded_at=datetime.now(UTC),
        snapshot={
            "filing": filing.model_dump(
                include={
                    "filing_number",
                    "state",
                    "filing_date",
                    "status",
                    "secured_parties",
                    "collateral",
                    "collateral_type",
                }
            ),
            "tracking": payload.model_dump(exclude={"run_id", "revision"}),
        },
    )
    db.add(row)
    try:
        await db.flush()
    except IntegrityError as exc:
        await db.rollback()
        raise HTTPException(409, _CONFLICT) from exc
    await application_profiles.log_profile_action(
        db,
        profile,
        user,
        "middesk.ucc_tracking",
        f"Updated UCC tracking ({len(payload.debt_ids)} linked debts, release {payload.release_status}).",
        metadata={
            "revision": row.revision,
            "filing_key": filing_key,
            "release_status": payload.release_status,
        },
    )
    result.filings[index] = _row(filing, filing_key, row, result.debts, current=True)
    return result
