"""Review exact PDFs before publishing them to an authorized loan customer.

Servicing staff retaining a document is not a customer-sharing decision. Original
contracts, offer snapshots and authorization evidence are never rewritten here.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from types import SimpleNamespace

from fastapi import HTTPException
from sqlalchemy import and_, func, select

from app.models.activity import Activity
from app.models.application_offer_delivery import (
    ApplicationOfferDelivery,
    ApplicationOfferDeliveryItem,
)
from app.models.bucket import BucketFile
from app.models.loan_document_release import LoanCustomerDocumentRelease as Release
from app.models.payments import AchMandate, PrivateFundingPaymentPlan
from app.models.production_package import (
    ProductionPackage,
    ProductionPackageRevision,
    ProductionTermSheet,
)
from app.models.servicing_contract import ServicingContract
from app.services import loan_servicing_payments as servicing
from app.services import servicing_documents
from app.services.application_offer_deliveries import snapshot_bytes


@dataclass(frozen=True)
class Candidate:
    key: str
    title: str
    customer_title: str
    digest: str
    version: str
    resource: object
    storage_version: str | None = None


def _candidate(
    facility, key, title, customer_title, digest, identity, resource, storage_version=None
):
    digest = str(digest or "").lower()
    if not re.fullmatch(r"[0-9a-f]{64}", digest):
        return None
    payload = {
        "facility_id": str(facility.id),
        "profile_id": str(facility.profile_id),
        "key": key,
        "digest": digest,
        "identity": identity,
    }
    version = hashlib.sha256(json.dumps(payload, sort_keys=True, default=str).encode()).hexdigest()
    return Candidate(key, title, customer_title, digest, version, resource, storage_version)


def _agreements(facility):
    package, revision, sheet = ProductionPackage, ProductionPackageRevision, ProductionTermSheet
    expected_version = (
        facility.term_sheet_version
        if facility.term_kind == "production_term_sheet"
        else facility.servicing_agreement_version
    )
    query = (
        select(package, revision)
        .join(
            revision,
            and_(revision.id == package.frozen_revision_id, revision.package_id == package.id),
        )
        .join(sheet, sheet.id == package.term_sheet_id)
        .where(
            package.profile_id == facility.profile_id,
            sheet.profile_id == facility.profile_id,
            sheet.version == expected_version,
            package.status == "executed",
            package.voided_at.is_(None),
            package.executed_at.is_not(None),
            package.executed_pdf_s3_key.is_not(None),
            package.executed_pdf_sha256.is_not(None),
            revision.status == "executed",
            revision.voided_at.is_(None),
        )
    )
    if facility.term_kind == "production_term_sheet":
        return query.where(package.term_sheet_id == facility.term_sheet_id)
    return query.where(
        package.term_sheet_id == facility.servicing_agreement_id,
        revision.id == facility.servicing_agreement_package_revision_id,
        func.lower(package.executed_pdf_sha256) == facility.servicing_agreement_sha256,
    )


def _certificates(facility):
    plan, mandate = PrivateFundingPaymentPlan, AchMandate
    return (
        select(mandate, BucketFile)
        .join(plan, plan.id == mandate.private_plan_id)
        .join(BucketFile, BucketFile.id == mandate.certificate_bucket_file_id)
        .where(
            plan.servicing_facility_id == facility.id,
            mandate.application_profile_id == facility.profile_id,
            mandate.certificate_s3_key == BucketFile.s3_key,
            mandate.certificate_sha256.is_not(None),
            mandate.signed_at.is_not(None),
            BucketFile.deleted_at.is_(None),
        )
    )


async def candidates(db, facility):
    items = {}

    def add(candidate):
        if candidate:
            items[candidate.key] = candidate

    item_model, delivery = ApplicationOfferDeliveryItem, ApplicationOfferDelivery
    item = await db.scalar(
        select(item_model)
        .join(delivery, delivery.id == item_model.delivery_id)
        .where(
            item_model.id == facility.offer_item_id,
            delivery.profile_id == facility.profile_id,
            item_model.kind == facility.term_kind,
            item_model.source_id == facility.term_sheet_id,
            item_model.source_version == facility.term_sheet_version,
            item_model.decision_status == "accepted",
        )
        .execution_options(populate_existing=True)
    )
    if item:
        add(
            _candidate(
                facility,
                "terms",
                "Accepted loan terms",
                "Accepted loan terms",
                item.sha256,
                {
                    "item": item.id,
                    "delivery": item.delivery_id,
                    "kind": item.kind,
                    "source": item.source_id,
                    "version": item.source_version,
                    "storage": item.storage_key,
                },
                item,
            )
        )
    for record in await db.scalars(
        select(ServicingContract)
        .where(ServicingContract.facility_id == facility.id)
        .execution_options(populate_existing=True)
    ):
        add(
            _candidate(
                facility,
                f"filed-{record.id}",
                record.title,
                f"Filed loan agreement · {record.executed_on}",
                record.sha256,
                {
                    "id": record.id,
                    "file": record.source_file_id,
                    "version": record.source_version_id,
                    "executed_on": record.executed_on,
                    "title": record.title,
                },
                record,
            )
        )
    for package, revision in await db.execute(
        _agreements(facility).execution_options(populate_existing=True)
    ):
        add(
            _candidate(
                facility,
                f"agreement-{package.id}",
                revision.document_title or "Executed loan agreement",
                "Executed loan agreement",
                package.executed_pdf_sha256,
                {
                    "package": package.id,
                    "revision": revision.id,
                    "sheet": package.term_sheet_id,
                    "sheet_version": facility.term_sheet_version
                    if facility.term_kind == "production_term_sheet"
                    else facility.servicing_agreement_version,
                    "storage": package.executed_pdf_s3_key,
                    "title": revision.document_title,
                },
                SimpleNamespace(s3_key=package.executed_pdf_s3_key, size_bytes=0),
            )
        )
    for mandate, file in await db.execute(
        _certificates(facility).execution_options(populate_existing=True)
    ):
        add(
            _candidate(
                facility,
                f"authorization-{mandate.id}",
                "Signed ACH authorization",
                "Signed ACH authorization",
                mandate.certificate_sha256,
                {
                    "mandate": mandate.id,
                    "plan": mandate.private_plan_id,
                    "file": file.id,
                    "storage": file.s3_key,
                    "storage_version": file.s3_version_id,
                    "status": mandate.status,
                },
                file,
                file.s3_version_id,
            )
        )
    return items


async def _releases(db, facility):
    return {
        r.document_key: r
        for r in await db.scalars(
            select(Release)
            .where(Release.facility_id == facility.id)
            .execution_options(populate_existing=True)
        )
    }


def _shared(candidate, release):
    return bool(
        release
        and release.shared
        and release.source_version == candidate.version
        and release.source_sha256 == candidate.digest
    )


async def staff_list(db, facility):
    releases = await _releases(db, facility)
    return {
        "items": [
            dict(
                key=c.key, title=c.title, shared=_shared(c, releases.get(c.key)), version=c.version
            )
            for c in (await candidates(db, facility)).values()
        ]
    }


async def customer_documents(db, facility):
    releases = await _releases(db, facility)
    return {
        c.key: c.customer_title
        for c in (await candidates(db, facility)).values()
        if _shared(c, releases.get(c.key))
    }


async def _current(db, facility, key):
    candidate = (await candidates(db, facility)).get(key)
    if candidate is None:
        raise HTTPException(404, "Loan document not found.")
    return candidate


async def _bytes(db, facility, candidate):
    kind = candidate.key.partition("-")[0]
    if kind == "terms":
        raw = await snapshot_bytes(candidate.resource)
    elif kind == "filed":
        raw = await servicing_documents.filed_contract_pdf(db, facility.id, candidate.resource.id)
    else:
        raw, _, _ = await asyncio.to_thread(
            servicing.read_private_pdf,
            candidate.resource,
            version_id=candidate.storage_version,
            expected_hash=candidate.digest,
        )
    if hashlib.sha256(raw).hexdigest() != candidate.digest:
        raise HTTPException(
            409, "This document differs from the reviewed copy. Refresh and review it again."
        )
    return raw


async def staff_pdf(db, facility, key):
    candidate = await _current(db, facility, key)
    return await _bytes(db, facility, candidate)


async def customer_pdf(db, facility, key):
    candidate = await _current(db, facility, key)
    if not _shared(candidate, (await _releases(db, facility)).get(key)):
        raise HTTPException(404, "Loan document not found.")
    raw = await _bytes(db, facility, candidate)
    # Storage can take long enough for the loan's identity or source to change.
    # Revalidate against the current row rather than the request's cached loan.
    await db.refresh(facility)
    current = await _current(db, facility, key)
    if current.version != candidate.version or not _shared(
        current, (await _releases(db, facility)).get(key)
    ):
        raise HTTPException(404, "Loan document not found.")
    return raw


async def set_shared(db, facility, user, key, *, shared, version):
    # The route holds the facility row lock, serializing new and existing approvals.
    candidate = await _current(db, facility, key)
    if candidate.version != version:
        raise HTTPException(409, "This document changed. Refresh and review the current copy.")
    if shared:
        await _bytes(db, facility, candidate)
        if (await _current(db, facility, key)).version != version:
            raise HTTPException(409, "This document changed. Refresh and review the current copy.")
    previous = (await _releases(db, facility)).get(key)
    if (
        previous
        and previous.shared == shared
        and previous.source_version == version
        and previous.source_sha256 == candidate.digest
    ):
        return await staff_list(db, facility)
    if previous is None:
        previous = Release(facility_id=facility.id, document_key=key)
        db.add(previous)
    previous.source_version = version
    previous.source_sha256 = candidate.digest
    previous.shared = shared
    previous.reviewed_by_user_id = user.id
    previous.reviewed_at = datetime.now(UTC)
    db.add(
        Activity(
            actor_id=user.id,
            kind="loan_portal.document_released" if shared else "loan_portal.document_revoked",
            summary="Customer loan document shared"
            if shared
            else "Customer loan document made private",
            payload={
                "facility_id": str(facility.id),
                "document_key": key,
                "source_version": version,
                "sha256": candidate.digest,
            },
        )
    )
    await db.flush()
    return await staff_list(db, facility)
