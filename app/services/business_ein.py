"""A file's business EIN, with explicit staff corrections above source evidence.

Reads use existing current analyses only. They never create an application,
download documents, rerun extraction, or persist an inferred identifier.
"""

from __future__ import annotations

import re
from datetime import UTC, datetime

from sqlalchemy import select

from app.models.application_profile import ApplicationExtractedFact
from app.models.bucket import BucketFileAnalysis
from app.schemas.business_ein import BusinessEinRead
from app.services.financial_tax_earnings import entities_match

FIELD = "business_ein"
MANUAL_METHOD = "staff_manual"


def normalize_ein(value: object) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError("Enter a 9-digit business EIN, like 12-3456789")
    value = value.strip()
    if not value:
        return None
    if not re.fullmatch(r"(?:[0-9]{9}|[0-9]{2}-[0-9]{7})", value):
        raise ValueError("Enter a 9-digit business EIN, like 12-3456789")
    digits = value.replace("-", "")
    if digits == "000000000":
        raise ValueError("Enter a 9-digit business EIN, like 12-3456789")
    return f"{digits[:2]}-{digits[2:]}"


def _get(row, key, default=None):
    return row.get(key, default) if isinstance(row, dict) else getattr(row, key, default)


def _scalar(value):
    return value.get("value") if isinstance(value, dict) else value


def _valid(value):
    try:
        return normalize_ein(_scalar(value))
    except ValueError:
        return None


def project(expected_business, manual_facts, sources, associations=None) -> BusinessEinRead:
    from app.services.document_associations import source_excluded

    for fact in manual_facts:
        if (_get(fact, "field_key") == FIELD and _get(fact, "extraction_method") == MANUAL_METHOD
                and _get(fact, "status") == "accepted"):
            value = _scalar(_get(fact, "value"))
            try:
                return BusinessEinRead(ein=normalize_ein(value), source="manual", source_label="Manually entered")
            except ValueError:
                return BusinessEinRead(source="manual", source_label="Review the saved EIN", conflict=True)

    candidates = {}
    for file, analysis in sources:
        association = (associations or {}).get(str(_get(file, "id")))
        if source_excluded(association):
            continue
        file_hash = _get(file, "content_hash")
        if (_get(file, "deleted_at") is not None or _get(file, "status", "uploaded") != "uploaded"
                or _get(file, "document_version_status", "current") != "current"
                or not _get(file, "is_current_document_version", True)
                or _get(analysis, "status") != "completed" or not file_hash
                or file_hash != _get(analysis, "content_hash")):
            continue
        payload = _get(analysis, "analysis")
        if not isinstance(payload, dict):
            continue
        # Names and EINs must come from the same entity block. Never search
        # arbitrary prose, owner records, tax_id, SSN, TIN, or ITIN fields.
        blocks = (
            (payload.get("business_identity"), ("legal_name",)),
            (payload.get("profile_facts"), ("legal_entity_name",)),
            (payload.get("key_facts"), ("business_name", "entity_name", "entity")),
        )
        for block, name_keys in blocks:
            if not isinstance(block, dict):
                continue
            names = [_scalar(block.get(key)) for key in name_keys]
            names = [name for name in names if isinstance(name, str) and name.strip()]
            if not names or not all(entities_match(expected_business, name) for name in names):
                continue
            for key in ("business_ein", "ein"):
                value = _valid(block.get(key))
                if value is not None:
                    candidates.setdefault(value, _get(file, "file_name") or "Uploaded file")
    if len(candidates) > 1:
        return BusinessEinRead(source_label="Conflicting EINs in matching files", conflict=True)
    if candidates:
        ein, label = next(iter(candidates.items()))
        return BusinessEinRead(ein=ein, source="file", source_label=label)
    return BusinessEinRead()


async def _manual_facts(db, profile, *, lock=False):
    query = select(ApplicationExtractedFact).where(
        ApplicationExtractedFact.profile_id == profile.id,
        ApplicationExtractedFact.field_key == FIELD,
        ApplicationExtractedFact.extraction_method == MANUAL_METHOD,
        ApplicationExtractedFact.status == "accepted",
    ).order_by(ApplicationExtractedFact.reviewed_at.desc(), ApplicationExtractedFact.created_at.desc(), ApplicationExtractedFact.id.desc())
    if lock:
        query = query.with_for_update()
    return list((await db.execute(query)).scalars().all())


async def _application_ein(db, profile, expected_business):
    """Already typed business information precedes any source projection."""
    from app.dealer_os.models import DealerBusiness
    from app.models.client_form import ClientForm
    from app.models.public_underwriting_intake import PublicUnderwritingIntake

    if getattr(profile, "intake_id", None):
        intake = await db.get(PublicUnderwritingIntake, profile.intake_id)
        state = getattr(intake, "intake_state", None) or {}
        desk = state.get("desk_facts") or {}
        if isinstance(desk, dict) and FIELD in desk:
            value = _valid(desk[FIELD])
            if desk[FIELD] in (None, "") or value:
                return BusinessEinRead(ein=value, source="manual", source_label="Business information")
    form = (await db.execute(select(ClientForm).where(
        ClientForm.profile_id == profile.id, ClientForm.kind == "re_application",
    ))).scalar_one_or_none()
    answers = getattr(form, "answers", None) or {}
    if isinstance(answers, dict) and "entity.ein" in answers:
        value = _valid(answers["entity.ein"])
        if answers["entity.ein"] in (None, "") or value:
            return BusinessEinRead(ein=value, source="manual", source_label="Application business information")
    declared = (await db.execute(select(ApplicationExtractedFact).where(
        ApplicationExtractedFact.profile_id == profile.id,
        ApplicationExtractedFact.field_key == FIELD,
        ApplicationExtractedFact.extraction_method == "application_form",
        ApplicationExtractedFact.status == "accepted",
    ).order_by(ApplicationExtractedFact.created_at.desc(), ApplicationExtractedFact.id.desc()).limit(1))).scalar_one_or_none()
    if declared is not None:
        return BusinessEinRead(ein=_valid(declared.value), source="manual", source_label="Application business information")
    if getattr(profile, "dealer_id", None):
        dealer = await db.get(DealerBusiness, profile.dealer_id)
        name = getattr(dealer, "legal_name", None) or getattr(dealer, "name", None)
        value = _valid(getattr(dealer, "ein", None))
        if value and entities_match(expected_business, name):
            return BusinessEinRead(ein=value, source="manual", source_label="Business information")
    return None


async def record_application(db, profile, ein) -> None:
    """Stage a new applicant's declared EIN in its canonical field, without staff impersonation."""
    value = normalize_ein(ein)
    if value is None:
        raise ValueError("A business EIN is required for this application.")
    current = await db.scalar(select(ApplicationExtractedFact).where(
        ApplicationExtractedFact.profile_id == profile.id, ApplicationExtractedFact.field_key == FIELD,
        ApplicationExtractedFact.extraction_method == "application_form", ApplicationExtractedFact.status == "accepted",
    ).limit(1))
    if current is not None:
        if _valid(current.value) != value:
            raise ValueError("This application's declared EIN has changed.")
        return
    db.add(ApplicationExtractedFact(profile_id=profile.id, field_key=FIELD, value={"value": value},
        normalized_value=value, extraction_method="application_form", status="accepted", confidence=1))
    await db.flush()


async def read(db, profile) -> BusinessEinRead:
    manual = await _manual_facts(db, profile)
    if manual:
        return project(None, manual, [])
    from app.services.document_associations import expected_business, load_context
    from app.services.financial_workspace import filter_current_files, source_files_for_profile

    expected = await expected_business(db, profile)
    application = await _application_ein(db, profile, expected)
    if application is not None:
        return application
    if not expected:
        return BusinessEinRead()
    files = await filter_current_files(db, await source_files_for_profile(db, profile))
    if not files:
        return BusinessEinRead()
    analyses = list((await db.execute(select(BucketFileAnalysis).where(
        BucketFileAnalysis.bucket_file_id.in_([file.id for file in files]),
    ).order_by(BucketFileAnalysis.analysis_version.desc(), BucketFileAnalysis.created_at.desc(), BucketFileAnalysis.id.desc()))).scalars().all())
    by_id = {file.id: file for file in files}
    latest = {}
    for analysis in analyses:
        file = by_id[analysis.bucket_file_id]
        if file.content_hash and analysis.content_hash == file.content_hash:
            latest.setdefault(file.id, analysis)
    associations = await load_context(db, profile, files, latest, expected_entity=expected)
    return project(expected, [], [(file, latest[file.id]) for file in files if file.id in latest], associations)


async def save(db, profile, user, ein) -> BusinessEinRead:
    from app.services.application_profiles import log_profile_action

    value = normalize_ein(ein)
    # Serialize staff overrides with extraction capture/review on this profile.
    await db.refresh(profile, with_for_update=True)
    for fact in await _manual_facts(db, profile, lock=True):
        fact.status = "superseded"
    db.add(ApplicationExtractedFact(profile_id=profile.id, field_key=FIELD, value={"value": value},
        normalized_value=value, extraction_method=MANUAL_METHOD, status="accepted",
        reviewed_by_user_id=user.id, reviewed_at=datetime.now(UTC)))
    # Audit the operation without duplicating the identifier in activity logs.
    await log_profile_action(db, profile, user, "business_ein.updated", "Cleared business EIN" if value is None else "Updated business EIN")
    await db.flush()
    return BusinessEinRead(ein=value, source="manual", source_label="Manually entered")
