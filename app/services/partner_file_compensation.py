"""Versioned working partner pricing; no fee collection or money movement."""
from decimal import Decimal
from types import SimpleNamespace

from fastapi import HTTPException
from sqlalchemy import select

from app.models.partner_workspace import PartnerFileCompensationVersion


def pricing_snapshot(terms, *, source, version, program_key):
    if terms is None:
        return None
    return {"method": terms.method, "value": str(Decimal(str(terms.value)).normalize()), "basis": terms.basis,
        "share_numerator": getattr(terms, "share_numerator", None), "share_denominator": getattr(terms, "share_denominator", None),
        "require_qc_collected": bool(terms.require_qc_collected), "source": source, "version": version,
        "program_key": program_key}


def pricing_signature(snapshot):
    from app.services.partner_workspace import fingerprint
    value = {key: (snapshot or {}).get(key) for key in ("method", "value", "basis", "require_qc_collected", "program_key", "share_numerator", "share_denominator")}
    if value["value"] is not None:
        value["value"] = str(Decimal(str(value["value"])).normalize())
    return fingerprint(value)


def as_terms(snapshot):
    return SimpleNamespace(**{**snapshot, "value": Decimal(str(snapshot["value"]))}) if snapshot else None


def financing_context(funding, financing_ref):
    ref = financing_ref or {}
    return {"funding_id": str(funding.id) if funding else None,
        "financing_ref": {key: ref[key] for key in ("term_kind", "term_sheet_id", "term_sheet_version") if key in ref}}


def context_matches(stored, current):
    # A not-yet-funded instruction can acquire its first funding confirmation,
    # but a previously identified cycle may never be reused for a later one.
    if not stored.get("funding_id"):
        return True
    return stored["funding_id"] == current.get("funding_id") and (
        not stored.get("financing_ref") or stored["financing_ref"] == current.get("financing_ref"))


def eligible_terms(terms, *, agreement, confirmed, active_agreement, funding, bound, cash):
    return bool(terms and confirmed and active_agreement and funding and terms.program_key == agreement.program_key
        and (not (terms.require_qc_collected or agreement.require_qc_collected) or bound and cash.get("complete"))
        and (terms.basis != "qc_collected_fees" or bound))


async def _row(db, user, intake_id):
    from app.services import partner_workspace as workspace
    workspace.require_desk(user)
    values = await workspace.earnings(db, user, intake_id=intake_id)
    if not values["items"]:
        raise HTTPException(404, "Referral file not found")
    return values["items"][0]


def context_signature(row):
    from app.services.partner_workspace import fingerprint
    agreement = row.get("_agreement")
    cycle = dict(row["_funding_cycle"]) if row["_funding_cycle"] else None
    if cycle:
        cycle["funded_amount"] = str(Decimal(str(cycle["funded_amount"])).normalize())
    return fingerprint({"intake_id": row["intake_id"], "company_id": row["beneficiary_company_id"],
        "program_keys": row["_program_keys"], "terms_version": row["compensation_terms_version"],
        "financing_program": row["_financing_program"],
        "working_pricing": row["_working_pricing"],
        "source_context": row["_source_context"], "funding_cycle": cycle,
        "agreement_id": row["agreement_id"], "agreement_status": getattr(agreement, "status", None),
        "agreement_proof": row["_proof_signature"], "default_pricing": row["_default_pricing"],
        "projected_principal": row["_principal_basis"], "projected_qc_fees": row["_qc_fee_basis"],
        "collection": row["_collection"], "payable_version": row["expected_version"],
        "campaign_facts": row.get("_campaign_facts"),
        "earned_cents": row["earned_cents"], "paid_cents": row["paid_cents"]})


def read_row(row):
    terms = row.get("_working_pricing") or {}
    basis = terms.get("basis")
    amount = row.get("_principal_basis") if basis == "funded_principal" else row.get("_qc_fee_basis") if basis == "qc_collected_fees" else row.get("_origination_basis") if basis == "qc_origination_fee" else None
    return {"intake_id": row["intake_id"], "company_id": row["beneficiary_company_id"],
        "program_keys": row["_program_keys"], "program_key": terms.get("program_key") or row["program_key"],
        "expected_version": row["compensation_terms_version"], "expected_context": context_signature(row),
        "source": row["compensation_source"], "method": terms.get("method"),
        "value": float(Decimal(terms["value"])) if terms.get("value") is not None else None,
        "basis": basis, "require_qc_collected": terms.get("require_qc_collected", True),
        "share_numerator": terms.get("share_numerator"), "share_denominator": terms.get("share_denominator"),
        "campaign_key": row.get("campaign_key"), "payout": row.get("payout"),
        "firm_requires_qc_collected": bool(row.get("_agreement") and row["_agreement"].require_qc_collected),
        "projected_cents": row["projected_cents"], "currency": "USD", "basis_amount_cents": round(amount * 100) if amount is not None else None,
        "amount_basis": "projected_principal" if basis == "funded_principal" else "projected_qc_fees" if basis == "qc_collected_fees" else "projected_qc_origination_fee" if basis == "qc_origination_fee" else "flat" if basis == "flat" else "unavailable",
        "basis_label": "Current financing principal" if basis == "funded_principal" else "Projected QC fees; earning requires actual collections" if basis == "qc_collected_fees" else "QC origination charge only; earned basis uses exact verified closing terms" if basis == "qc_origination_fee" else "Flat amount" if basis == "flat" else "Financial basis unavailable",
        "principal_basis_cents": round(row["_principal_basis"] * 100) if row["_principal_basis"] is not None else None,
        "projected_qc_fee_basis_cents": round(row["_qc_fee_basis"] * 100) if row["_qc_fee_basis"] is not None else None,
        "earned_cents": row["earned_cents"], "paid_cents": row["paid_cents"], "outstanding_cents": row["outstanding_cents"],
        "earned_basis": row["earned_basis"], "requires_review": row["requires_review"],
        "requires_amendment": row["requires_amendment"], "earning_eligible": row["_working_target_cents"] is not None,
        "amendment_target_cents": row["_working_target_cents"],
        "amendment_delta_cents": row["_working_target_cents"] - row["earned_cents"] if row["_working_target_cents"] is not None else None,
        "can_edit": True}


async def read(db, user, intake_id):
    return read_row(await _row(db, user, intake_id))


async def preview(db, user, intake_id, payload):
    from app.services import partner_workspace as workspace
    current = await _row(db, user, intake_id)
    if payload.expected_context != context_signature(current):
        raise HTTPException(409, "File pricing or its financial context changed. Reload before previewing")
    if payload.program_key not in current["_program_keys"]:
        raise HTTPException(409, "Choose a current program on this exact file")
    if payload.method == "ratio" and current.get("campaign_key") != "tax-season-2027":
        raise HTTPException(422, "Exact origination shares require an explicitly reviewed tax campaign agreement")
    if payload.mode == "file_override" and payload.require_qc_collected is False and current["_agreement"] and current["_agreement"].require_qc_collected:
        raise HTTPException(422, "The signed firm agreement requires QC collection; file terms can require a stricter condition, not waive it")
    proposed = SimpleNamespace(**payload.model_dump(exclude={"expected_context"}),
        company_id=current["beneficiary_company_id"], version=current["compensation_terms_version"],
        source_context=current["_source_context"])
    values = await workspace.earnings(db, user, intake_id=intake_id, proposed_terms=proposed)
    result = read_row(values["items"][0])
    result["expected_context"] = payload.expected_context
    result["preview"] = True
    return result


async def write(db, user, intake_id, payload):
    from app.services import partner_workspace as workspace
    workspace.require_desk(user)
    intake = await workspace.lock_earnings_sources(db, intake_id)
    link = await workspace.file_link(db, intake, user, create=True)
    digest = workspace.fingerprint(payload.model_dump(exclude={"idempotency_key", "expected_context", "expected_version"}))
    # Current ACL and exact file lock precede retry replay; lost ACK never
    # creates another version even after the context/version has advanced.
    prior = await db.scalar(select(PartnerFileCompensationVersion).where(
        PartnerFileCompensationVersion.intake_id == intake_id,
        PartnerFileCompensationVersion.idempotency_key == payload.idempotency_key).execution_options(populate_existing=True))
    if prior:
        if prior.request_fingerprint != digest or prior.company_id != link.company_id:
            raise HTTPException(409, "Retry key belongs to different file pricing")
        return {**await read(db, user, intake_id), "saved_version": prior.version, "deduplicated": True}
    current = await _row(db, user, intake_id)
    if current["_agreement"]:
        from app.models.bucket import BucketFile
        from app.models.partner_workspace import PartnerCompensationAgreement
        agreement = await db.get(PartnerCompensationAgreement, current["_agreement"].id,
            with_for_update=True, populate_existing=True)
        await db.get(BucketFile, agreement.signed_document_file_id, with_for_update=True, populate_existing=True)
        current = await _row(db, user, intake_id)
    if payload.expected_version != current["compensation_terms_version"] or payload.expected_context != context_signature(current):
        raise HTTPException(409, "The file pricing or its financial basis changed. Reload before saving")
    if payload.program_key not in current["_program_keys"]:
        raise HTTPException(409, "Choose a current program on this exact file")
    if payload.method == "ratio" and current.get("campaign_key") != "tax-season-2027":
        raise HTTPException(422, "Exact origination shares require an explicitly reviewed tax campaign agreement")
    if payload.mode == "file_override" and payload.require_qc_collected is False and current["_agreement"] and current["_agreement"].require_qc_collected:
        raise HTTPException(422, "The signed firm agreement requires QC collection; file terms can require a stricter condition, not waive it")
    row = PartnerFileCompensationVersion(intake_id=intake_id, company_id=link.company_id, version=payload.expected_version + 1,
        source_context=current["_source_context"], created_by_user_id=user.id, created_at=workspace.now(),
        request_fingerprint=digest, **payload.model_dump(exclude={"expected_version", "expected_context"}))
    db.add(row)
    await db.flush()
    workspace.audit(db, link.company_id, user, "compensation.file_terms_saved", row.id,
        before={"version": current["compensation_terms_version"], "pricing": current["_working_pricing"]},
        after={"version": row.version, "mode": row.mode, "program_key": row.program_key,
            "method": row.method, "value": str(row.value) if row.value is not None else None,
            "basis": row.basis, "require_qc_collected": row.require_qc_collected, "reason": row.reason})
    return {**await read(db, user, intake_id), "saved_version": row.version, "deduplicated": False}
