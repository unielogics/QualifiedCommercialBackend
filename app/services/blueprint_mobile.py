"""Mobile playbook source collection and evidence readiness."""
from __future__ import annotations

import hashlib
from datetime import UTC, datetime
from uuid import uuid5

import fitz
from fastapi import HTTPException
from sqlalchemy import select

from app.config import get_settings
from app.models.bucket import BucketFile
from app.services.blueprint_verification import mobile

IMAGE_TYPES = {"image/jpeg": "jpeg", "image/png": "png", "image/webp": "webp"}
PHOTO_SOURCE = "Blueprint tax-return photo"
PACKET_TYPE = "blueprint_tax_packet"


def evidence_progress(answers, evidence):
    accounts = [{"key": row["key"], "label": row["label"], "complete_months": row.get("complete_months", 0)}
                for row in evidence.get("bank_accounts", []) if row.get("plaid")]
    key = evidence.get("selected_bank_account_key")
    selected = next((row for row in accounts if row["key"] == key), None)
    count = selected["complete_months"] if selected else 0
    tax = evidence.get("tax_evidence") or {}
    proposed = evidence.get("suggested_answers") or {}
    tax_ready = (tax.get("status") == "ready" and evidence.get("selected_source_file_id")
                 and proposed.get("tax_year") and proposed.get("tax_income") is not None)
    return {"accounts": accounts, "selected_account": key if selected else None, "bank_months": count,
            "bank_ready": count >= 3, "processing": bool(evidence.get("processing")),
            "tax_status": "ready" if tax_ready else "review" if tax.get("status") == "conflict"
            else "processing" if evidence.get("processing") else "pending",
            "tax_upload_required": answers.get("tax_input_mode") == "upload"}


def assessable_answers(intake, answers, evidence):
    from app.services.blueprint_evidence import STATEMENT_ANSWER_KEYS, statement_backed_answers

    sanitized = statement_backed_answers(answers, evidence)
    if not mobile(intake):
        return sanitized
    progress = evidence_progress(answers, evidence)
    proposed = evidence.get("suggested_answers") or {}
    if progress["bank_ready"] and answers.get("bank_input_mode") != "later":
        sanitized.update({key: proposed[key] for key in STATEMENT_ANSWER_KEYS if key in proposed})
        sanitized["bank_months"] = [row for row in sanitized["bank_months"] if row.get("complete_month") is True]
        sanitized["bank_account_key"] = progress["selected_account"]
    else:
        for key in STATEMENT_ANSWER_KEYS:
            sanitized.pop(key, None)
    if answers.get("tax_input_mode") == "later":
        for key in ("tax_form", "tax_year", "annual_revenue", "tax_income", "period_months",
                    "cost_of_goods_sold", "interest", "depreciation", "amortization"):
            sanitized.pop(key, None)
    elif progress["tax_status"] == "ready" and answers.get("tax_input_mode") == "upload":
        for key in ("tax_form", "tax_year", "annual_revenue", "tax_income", "period_months",
                    "cost_of_goods_sold", "interest", "depreciation", "amortization"):
            if sanitized.get(key) is None and proposed.get(key) is not None:
                sanitized[key] = proposed[key]
    return sanitized


async def create_tax_packet(db, intake, link, file_ids, request):
    from app.routers import dealer_ai_intake as core
    from app.services.document_versions import mark_received
    from app.services.payment_authorization import _private_s3_client, put_private_s3_object

    unique = list(dict.fromkeys(file_ids))
    if len(unique) != len(file_ids):
        raise HTTPException(422, "Choose each return page once.")
    mark = hashlib.sha256(":".join(map(str, unique)).encode()).hexdigest()
    packet_id = uuid5(intake.id, f"blueprint-tax:{mark}")
    existing = await db.get(BucketFile, packet_id)
    if existing is not None:
        return {"pages": len(unique), "status": "processing"}
    sources = (await db.execute(select(BucketFile).where(
        BucketFile.id.in_(unique), BucketFile.bucket_id == intake.bucket_id, BucketFile.upload_link_id == link.id,
        BucketFile.source_detail == PHOTO_SOURCE, BucketFile.status == "uploaded", BucketFile.deleted_at.is_(None),
    ))).scalars().all()
    files = {file.id: file for file in sources}
    if len(files) != len(unique) or len({file.requested_document_id for file in files.values()}) != 1:
        raise HTTPException(422, "Add the pages of this return from your playbook.")
    if sum(file.size_bytes for file in files.values()) > 45 * 1024 * 1024:
        raise HTTPException(422, "The return images are too large. Use smaller photos.")
    settings = get_settings()
    storage = _private_s3_client()
    output = fitz.open()
    try:
        for file_id in unique:
            row = files[file_id]
            params = {"Bucket": settings.s3_bucket, "Key": row.s3_key}
            if row.s3_version_id:
                params["VersionId"] = row.s3_version_id
            get_result = storage.get_object(**params)
            with get_result["Body"] as body:
                raw = body.read(12 * 1024 * 1024 + 1)
            if not raw or len(raw) > 12 * 1024 * 1024:
                raise HTTPException(422, "Use a smaller photo of the return page.")
            try:
                with fitz.open(stream=raw, filetype=IMAGE_TYPES[row.content_type]) as source:
                    pdf = source.convert_to_pdf()
                    with fitz.open(stream=pdf, filetype="pdf") as page:
                        output.insert_pdf(page)
            except (ValueError, RuntimeError, KeyError) as exc:
                raise HTTPException(422, "A return page could not be read. Retake that photo.") from exc
        content = output.tobytes(garbage=4, deflate=True)
    finally:
        output.close()
    key = f"{settings.buckets_s3_prefix}/blueprints/{intake.bucket_id}/return-{mark}.pdf"
    stored = put_private_s3_object(key=key, body=content, content_type="application/pdf", prevent_overwrite=True)
    packet = BucketFile(id=packet_id, bucket_id=intake.bucket_id, upload_link_id=link.id,
                        requested_document_id=sources[0].requested_document_id,
                        file_name="Latest filed return — combined photos.pdf", content_type="application/pdf",
                        size_bytes=len(content), s3_key=key, s3_version_id=stored.get("version_id"),
                        status="uploaded", uploaded_by_name=intake.full_name, source_kind="system_generated",
                        source_detail="Tax return from owner photos", source_entity_type=PACKET_TYPE,
                        source_entity_id=intake.id, source_immutable_ref=mark, content_hash=hashlib.sha256(content).hexdigest())
    db.add(packet)
    await db.flush()
    await mark_received(db, packet)
    await core._reconcile_completed_bucket_file(db, packet, request, actor_name=intake.full_name, actor_email=intake.email)
    intake_data = dict((intake.intake_state or {}).get("blueprint") or {})
    intake_data.update(selected_return_packet=str(packet.id), updated_at=datetime.now(UTC).isoformat(),
                       answers={**(intake_data.get("answers") or {}), "tax_input_mode": "upload"})
    intake.intake_state = {**intake.intake_state, "blueprint": intake_data}
    await db.commit()
    return {"pages": len(unique), "status": "processing"}
