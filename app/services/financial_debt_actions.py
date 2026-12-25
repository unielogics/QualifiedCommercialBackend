"""Staff reconciliation changes drafts; publication alone changes the ledger."""

from __future__ import annotations

from contextlib import contextmanager
from copy import deepcopy
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any
from uuid import UUID

from fastapi import HTTPException
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.financial_debt_evidence import FinancialDebtEvidence

PAYOFF_REVIEW_KEY = "closing_payoff_review"
_PAYOFF_TRANSITION_KEY = "approved_payoff_review_transition"


@contextmanager
def reviewed_payoff_transition(db, profile_id, row_id, review):
    """Private server authorization; no field in a form body can grant it."""
    previous = db.info.get(_PAYOFF_TRANSITION_KEY)
    db.info[_PAYOFF_TRANSITION_KEY] = {"profile_id": str(profile_id), "row_id": str(row_id), "review": deepcopy(review)}
    try:
        yield
    finally:
        if previous is None:
            db.info.pop(_PAYOFF_TRANSITION_KEY, None)
        else:
            db.info[_PAYOFF_TRANSITION_KEY] = previous


def preserve_payoff_reviews(db, profile_id, body: dict, previous: dict) -> None:
    """Generic draft/import/restore writes cannot author or erase staff review.

    An owned draft retains an explicitly reviewed document selection until its
    later publication. New imports can supply figures, never this authority.
    """
    prior = {str(row.get("id")): row for row in previous.get("debts", [])}
    approval = getattr(db, "info", {}).get(_PAYOFF_TRANSITION_KEY) or {}
    for row in body.get("debts", []):
        original_evidence = row.get("evidence")
        evidence = original_evidence if isinstance(original_evidence, dict) else {}
        evidence = deepcopy(evidence)
        supplied = evidence.get(PAYOFF_REVIEW_KEY)
        if (approval.get("profile_id") == str(profile_id) and approval.get("row_id") == str(row.get("id"))
            and supplied == approval.get("review")):
            row["evidence"] = evidence
            continue
        known = prior.get(str(row.get("id")), {}).get("evidence") or {}
        if isinstance(known, dict) and PAYOFF_REVIEW_KEY in known:
            evidence[PAYOFF_REVIEW_KEY] = deepcopy(known[PAYOFF_REVIEW_KEY])
        else:
            evidence.pop(PAYOFF_REVIEW_KEY, None)
            old_row = prior.get(str(row.get("id")), {})
            old_source = next((str(item.get("file_id")) for item in old_row.get("evidence_links", [])
                if item.get("role") == "payoff" and item.get("is_current")), None)
            new_source = next((str(item.get("file_id")) for item in row.get("evidence_links", [])
                if item.get("role") == "payoff" and item.get("is_current")), None)
            try:
                current_amount, old_amount = row.get("payoff_amount"), old_row.get("payoff_amount")
                same_amount = current_amount is None and old_amount is None or current_amount is not None and old_amount is not None and Decimal(str(current_amount)) == Decimal(str(old_amount))
            except Exception:  # noqa: BLE001
                same_amount = False
            if (not same_amount
                or old_source is not None and old_source != new_source):
                evidence[PAYOFF_REVIEW_KEY] = {"kind": "unreviewed", "amount": row.get("payoff_amount")}
        if evidence or isinstance(original_evidence, dict):
            row["evidence"] = evidence


def independent_payoff_source(file) -> bool:
    """An illustration or our own schedule cannot evidence its own quote."""
    from app.services.provenance import is_internal_package_output

    return bool(file is not None and not is_internal_package_output(file)
        and getattr(file, "source_kind", None) not in {"generated", "drafted_form"}
        and not str(getattr(file, "source_detail", None) or "").startswith("financial_version:"))


def payoff_quote_metadata(row: dict) -> dict:
    evidence = row.get("evidence")
    review = evidence.get(PAYOFF_REVIEW_KEY) if isinstance(evidence, dict) else None
    return review if isinstance(review, dict) else {}


def public_payoff_quote(row: dict) -> dict:
    review = payoff_quote_metadata(row)
    return {key: review.get(key) for key in ("kind", "quoted_on", "good_through")}


def manual_payoff_review_reason(row: dict, *, today: date | None = None, check_expiry: bool = True) -> str | None:
    """Staff review is explicit, and is not lender verification or a payment."""
    from app.services.local_time import firm_today

    evidence = row.get("evidence")
    if not isinstance(evidence, dict) or PAYOFF_REVIEW_KEY not in evidence:
        return None
    review = payoff_quote_metadata(row)
    if not review or not isinstance(review.get("kind"), str) or review.get("kind") not in {"manual", "pdf", "cleared", "legacy_document"}:
        return "The recorded payoff review is incomplete. Review and save the current quote."
    current, reviewed = row.get("payoff_amount"), review.get("amount")
    try:
        same = current is None and reviewed is None or current is not None and reviewed is not None and Decimal(str(current)) == Decimal(str(reviewed))
    except Exception:  # noqa: BLE001 - malformed historical review is unavailable
        same = False
    if not same:
        return "The payoff amount changed after its staff review. Review and save the current quote."
    if current is None:
        return None
    today = today or firm_today()
    for key in ("quoted_on", "good_through"):
        if review.get(key):
            try:
                day = date.fromisoformat(review[key])
            except (TypeError, ValueError):
                return "The recorded payoff quote date needs review."
            if key == "quoted_on" and day > today:
                return "The payoff quote is dated in the future and needs review."
            if key == "good_through" and check_expiry and day < today:
                return "The payoff quote's good-through date has passed. Review a current quote before using it."
    return None


async def manual_payoff_review_debt_ids(db, profile_id: UUID, *, check_expiry: bool = True) -> set[str]:
    if not isinstance(db, AsyncSession):
        return set()
    from app.dealer_os.models import DealerDebt
    from app.models.application_profile import ApplicationProfile
    from app.models.bucket import BucketFile
    from app.services.financial_version_selection import accepted_debt_schedule_snapshot

    version = await accepted_debt_schedule_snapshot(db, profile_id)
    if version is not None:
        rows = version.body.get("debts") or []
    else:
        projected = (await db.execute(select(DealerDebt).where(DealerDebt.profile_id == profile_id))).scalars().all()
        rows = [{"id": str(row.id), "payoff_amount": row.payoff_amount, "evidence": row.evidence} for row in projected]
    flagged, sources = set(), {}
    for row in rows:
        if manual_payoff_review_reason(row, check_expiry=check_expiry):
            flagged.add(str(row.get("id")))
        review = payoff_quote_metadata(row)
        if review.get("kind") == "pdf" and row.get("payoff_amount") is not None:
            try:
                sources[str(row["id"])] = (UUID(str(review["source_file_id"])), review)
            except (KeyError, ValueError, TypeError):
                flagged.add(str(row.get("id")))
    if sources:
        ids = {item[0] for item in sources.values()}
        usable = await reviewed_payoff_source_ids(db, ids)
        files = {file.id: file for file in (await db.execute(select(BucketFile).where(BucketFile.id.in_(ids))
            .execution_options(populate_existing=True))).scalars()}
        profile = await db.get(ApplicationProfile, profile_id)
        for row_id, (file_id, review) in sources.items():
            file = files.get(file_id)
            if (file_id not in usable or file is None or not independent_payoff_source(file) or file.deleted_at is not None or profile is None
                or file.bucket_id != profile.primary_bucket_id
                or file.content_hash != review.get("source_hash") or file.s3_key != review.get("source_s3_key")
                or file.s3_version_id != review.get("source_s3_version_id")):
                flagged.add(row_id)
    return flagged


def active_debt(row: Any) -> bool:
    if isinstance(row, dict):
        return row.get("status", "active") == "active" and not row.get("duplicate_of_id")
    return getattr(row, "status", "active") == "active" and not getattr(row, "duplicate_of_id", None)


def closing_history(rows: list[dict]) -> dict[str, dict]:
    paid_ids = {str(row["id"]) for row in rows if row.get("status") == "paid_off"}
    return {str(row["id"]): row for row in rows
            if str(row["id"]) in paid_ids or str(row.get("duplicate_of_id")) in paid_ids}


def already_paid(row: dict) -> bool:
    """A reversible schedule exclusion, distinct from a payment posted at closing."""
    evidence = row.get("evidence")
    removed = evidence.get("removed") if isinstance(evidence, dict) else None
    return row.get("status") == "dismissed" and isinstance(removed, dict) and removed.get("reason") == "paid_off"


def preserve_closing_history(body: dict, previous: dict) -> None:
    """Editable forms may omit excluded rows. Keep the closing record and its aliases."""
    previous_rows = previous.get("debts") or []
    history = closing_history(previous_rows)
    settled = {
        str(row["id"]): row for row in previous_rows
        if already_paid(row) or (
            row.get("status") == "dismissed" and isinstance(row.get("evidence"), dict)
            and row["evidence"].get("servicing_loan_id")
        )
    }
    if not history and not settled:
        return
    rows = body.setdefault("debts", [])
    incoming = {str(row.get("id")): row for row in rows if isinstance(row, dict)}
    rows.extend(deepcopy(row) for key, row in settled.items() if key not in incoming)
    for key, closed in history.items():
        if key not in incoming:
            rows.append(deepcopy(closed))
        elif incoming[key] != closed:
            raise HTTPException(409, "This obligation is part of a recorded payoff. Its closing history is read-only.")


def apply_debt_action(body: dict, action: dict, *, actor_id: str | None = None,
                      actor_name: str | None = None) -> dict:
    """Pure, lossless transition. UUIDs, amounts, provenance and aliases survive."""
    result = deepcopy(body)
    rows = result.get("debts") or []
    by_id = {str(row.get("id")): row for row in rows if isinstance(row, dict) and row.get("id")}
    row_id = str(action["row_id"])
    row = by_id.get(row_id)
    if row is None:
        raise HTTPException(404, "The obligation is not on this financial draft")
    if row_id in closing_history(rows):
        raise HTTPException(409, "This obligation was paid at closing. Its history is read-only.")
    op = action["op"]
    stamp = datetime.now(UTC).isoformat()
    if op in {"delete", "mark_paid_off"}:
        if op == "mark_paid_off":
            if already_paid(row):
                return result
            if not active_debt(row):
                raise HTTPException(409, "Only an active debt can be marked already paid off.")
            evidence = row.get("evidence")
            row["evidence"] = {**(evidence if isinstance(evidence, dict) else {}), "removed": {
                "reason": "paid_off", "by": actor_id, "by_name": actor_name, "at": stamp,
            }}
        row["status"] = "dismissed"
        # Removing the surviving obligation removes its excluded aliases from
        # the live group too; all source rows and links remain recoverable.
        for alias in rows:
            if str(alias.get("duplicate_of_id") or "") == row_id:
                alias["previous_duplicate_of_id"] = row_id
                alias["duplicate_of_id"] = None
                alias["status"] = "dismissed"
    elif op == "restore":
        if isinstance(row.get("evidence"), dict):
            row["evidence"].pop("removed", None)
        row["status"] = "active"
        row["duplicate_of_id"] = None
        result["no_debt"] = False
    elif op == "duplicate":
        target_id = str(action.get("target_row_id") or "")
        target = by_id.get(target_id)
        if target_id == row_id or target is None or not active_debt(target):
            raise HTTPException(422, "Choose a different active obligation on this file")
        # Retarget dependent aliases as a unit so there are no duplicate chains.
        for other in rows:
            if str(other.get("duplicate_of_id") or "") == row_id:
                other["duplicate_of_id"] = target_id
        row["status"] = "duplicate"
        row["duplicate_of_id"] = target_id
    else:
        file_id = str(action.get("file_id") or "")
        if not file_id:
            raise HTTPException(422, "Choose a document")
        links = row.setdefault("evidence_links", [])
        role = action.get("role") or ("payoff" if op == "select_payoff" else "supporting")
        link = next((item for item in links if str(item.get("file_id")) == file_id and item.get("role") == role), None)
        if op == "link_document":
            if link is None:
                link = {"file_id": file_id, "role": role, "is_current": False}
                links.append(link)
        elif op == "unlink_document":
            row["evidence_links"] = [item for item in links if not (str(item.get("file_id")) == file_id and item.get("role") == role)]
            if link and link.get("is_current"):
                row["payoff_amount"] = None
                row["payoff_date"] = None
        elif op == "select_payoff":
            if link is None or role != "payoff":
                raise HTTPException(422, "Link this document as a payoff letter first")
            for item in links:
                item["is_current"] = item is link
            for key in ("payoff_amount", "payoff_date"):
                if key in action:
                    link[key] = str(action[key]) if action[key] is not None else None
                row[key] = link.get(key)
        else:
            raise HTTPException(422, "Unsupported debt action")
        if link is not None and op == "link_document":
            for key in ("payoff_amount", "payoff_date"):
                if action.get(key) is not None:
                    link[key] = str(action[key])
    audit = list(result.get("reconciliation_history") or [])
    audit.append({"op": op, "row_id": row_id, "target_row_id": str(action.get("target_row_id") or "") or None,
                  "file_id": str(action.get("file_id") or "") or None,
                  "actor_id": actor_id, "at": stamp})
    result["reconciliation_history"] = audit
    return result


async def sync_debt_evidence_links(db: AsyncSession, profile: Any, row: Any, links: list[dict]) -> None:
    """Replace the published projection from the frozen version snapshot."""
    await db.execute(delete(FinancialDebtEvidence).where(FinancialDebtEvidence.debt_id == row.id,
                                                        FinancialDebtEvidence.profile_id == profile.id))
    await db.flush()
    seen = set()
    current = False
    for item in links or []:
        role = item.get("role")
        key = (str(item.get("file_id")), role)
        if key in seen or role not in {"agreement", "payoff", "supporting"}:
            continue
        seen.add(key)
        is_current = role == "payoff" and bool(item.get("is_current")) and not current
        current = current or is_current
        db.add(FinancialDebtEvidence(
            profile_id=profile.id, debt_id=row.id, file_id=UUID(key[0]), role=role,
            is_current=is_current,
            payoff_amount=Decimal(str(item["payoff_amount"])) if item.get("payoff_amount") is not None else None,
            payoff_date=date.fromisoformat(str(item["payoff_date"])) if item.get("payoff_date") else None,
        ))
    await db.flush()


async def debt_evidence_by_row(db: AsyncSession, profile_id: UUID) -> dict[str, list[dict]]:
    links = (await db.execute(select(FinancialDebtEvidence).where(FinancialDebtEvidence.profile_id == profile_id))).scalars().all()
    result: dict[str, list[dict]] = {}
    for link in links:
        result.setdefault(str(link.debt_id), []).append({
            "file_id": str(link.file_id), "role": link.role, "is_current": link.is_current,
            "payoff_amount": str(link.payoff_amount) if link.payoff_amount is not None else None,
            "payoff_date": link.payoff_date.isoformat() if link.payoff_date else None,
        })
    return result


async def superseded_payoff_debt_ids(db: AsyncSession, profile_id: UUID) -> set[str]:
    """Published payoff reviews stop being today's quote after replacement.

    Keep the saved version and ledger untouched. A replacement's proposed
    amount becomes financial truth only through a reviewed new form version.
    """
    if not isinstance(getattr(db, "info", None), dict):
        return set()
    links = list((await db.execute(select(FinancialDebtEvidence).where(
        FinancialDebtEvidence.profile_id == profile_id,
        FinancialDebtEvidence.role == "payoff", FinancialDebtEvidence.is_current.is_(True),
    ))).scalars().all())
    current = await reviewed_payoff_source_ids(db, {link.file_id for link in links})
    return {str(link.debt_id) for link in links if link.file_id not in current} | await manual_payoff_review_debt_ids(db, profile_id)


async def reviewed_payoff_source_ids(db: AsyncSession, file_ids: set[UUID]) -> set[UUID]:
    """A saved staff payoff review can accept a readable pending source.

    Financial publication is its own review. It does not require a second
    general-document signoff, but cannot revive old, rejected, failed, or
    confidently mismatched evidence.
    """
    if not file_ids or not isinstance(getattr(db, "info", None), dict):
        return set(file_ids)
    from app.models.bucket import BucketFile, BucketFileAnalysis
    from app.services.document_version_selection import latest_document_file_clause

    files = list((await db.execute(select(BucketFile).where(
        BucketFile.id.in_(file_ids), latest_document_file_clause(BucketFile.id),
        BucketFile.status == "uploaded", BucketFile.document_version_status.in_(["pending", "current"]),
    ))).scalars().all())
    by_id = {file.id: file for file in files}
    if not by_id:
        return set()
    analyses = list((await db.execute(select(BucketFileAnalysis).where(
        BucketFileAnalysis.bucket_file_id.in_(by_id),
        BucketFileAnalysis.status == "completed",
    ).order_by(BucketFileAnalysis.analysis_version.desc(), BucketFileAnalysis.created_at.desc(), BucketFileAnalysis.id.desc()))).scalars().all())
    seen = set()
    for analysis in analyses:
        source = by_id.get(analysis.bucket_file_id)
        if source is None or analysis.bucket_file_id in seen or source.content_hash and analysis.content_hash != source.content_hash:
            continue
        seen.add(analysis.bucket_file_id)
        review = (analysis.analysis or {}).get("document_version_review") or {}
        if review.get("status") == "identity_mismatch":
            by_id.pop(analysis.bucket_file_id, None)
    return set(by_id)


def payoff_review_projection(rows: list[dict], superseded_ids: set[str]) -> list[dict]:
    result = deepcopy(rows)
    for row in result:
        if str(row.get("id")) in superseded_ids:
            row["published_payoff_amount"] = row.get("payoff_amount")
            row["payoff_amount"] = None
            row["payoff_requires_review"] = True
            row["payoff_review_reason"] = manual_payoff_review_reason(row) or "A newer or unavailable payoff document must be reviewed and saved before this amount can be used."
    return result

