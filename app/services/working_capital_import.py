"""Private, transaction-scoped configuration import for the staff Programs editor."""

from __future__ import annotations

import hashlib
import json
from typing import Literal

from fastapi import HTTPException, Request
from pydantic import BaseModel, ConfigDict, ValidationError
from sqlalchemy import or_, select, text
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.ai_playbook import AICollectionRequirement
from app.models.funding_program import FundingProgramCatalog
from app.models.user import User
from app.schemas.funding_program import (
    FundingProgramCommercialTermsCreate,
    FundingProgramCreate,
    FundingProgramRequirementWrite,
    FundingProgramScopePatch,
    FundingProgramScopeWrite,
    FundingProgramVersionCreate,
)
from app.services import funding_programs
from app.services.program_rules import ProgramRuleError, validate_rules
from app.services.public_funding_programs import public_catalog
from app.services.quidity_working_capital import private_metadata
from app.services.working_capital_program import PROGRAM_KEY

MAX_IMPORT_BYTES = 4 * 1024 * 1024


class PrivateProgramImport(BaseModel):
    model_config = ConfigDict(extra="forbid")
    format_version: Literal[1]
    catalog: FundingProgramCreate
    criteria: FundingProgramVersionCreate
    commercial_terms: FundingProgramCommercialTermsCreate


class PrivateProgramImportResult(BaseModel):
    program_key: str
    name: str
    criteria_version: int
    terms_version: int
    rule_count: int
    requirement_count: int
    scope_count: int
    digest: str
    catalog_digest: str
    exists: bool
    published: bool
    changed: bool
    catalog_changed: bool
    criteria_changed: bool
    commercial_terms_changed: bool


def digest(value) -> str:
    canonical = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


async def read_import(request: Request) -> tuple[PrivateProgramImport, str]:
    raw = bytearray()
    async for chunk in request.stream():
        if len(raw) + len(chunk) > MAX_IMPORT_BYTES:
            raise HTTPException(413, "The program file exceeds 4 MiB.")
        raw.extend(chunk)
    try:
        value = json.loads(raw)
        payload = PrivateProgramImport.model_validate(value)
        return payload, digest(value)
    except (ValueError, TypeError, RecursionError):
        # Pydantic errors may include the entire confidential source dictionary.
        raise HTTPException(422, "Invalid program JSON or unsupported configuration format.") from None


def _scope_values(scopes):
    rows = [FundingProgramScopeWrite.model_validate(row, from_attributes=True).model_dump() for row in scopes]
    return sorted(rows, key=lambda row: (row["vertical"], row["scope_key"]))


def _catalog_values(catalog, scopes):
    return {
        "public_slug": catalog.public_slug, "name": catalog.name.strip(),
        "short_description": (catalog.short_description or "").strip() or None,
        "aliases": list(dict.fromkeys(catalog.aliases)), "display_order": catalog.display_order,
        "scopes": _scope_values(scopes),
    }


def _term_values(terms):
    result = {field: getattr(terms, field) for field in FundingProgramCommercialTermsCreate.model_fields
              if field not in {"reason", "confirmed"}}
    result["disclosures"] = [value.strip() for value in result["disclosures"] if value.strip()]
    result["source_reference"] = (result["source_reference"] or "").strip() or None
    for field in ("minimum_amount", "maximum_amount", "minimum_pricing", "maximum_pricing",
                  "qc_fee_cap_percent", "qc_fee_default_percent"):
        if result[field] is not None:
            result[field] = float(result[field])
    return result


def _requirements(rows):
    data = [FundingProgramRequirementWrite.model_validate(row, from_attributes=True).model_dump() for row in rows]
    for row in data:
        row["label"] = row["label"].strip()
    return sorted(data, key=lambda row: (row["display_order"], row["requirement_key"]))


def _rule_count(fit):
    if isinstance(fit, dict):
        return int("field" in fit) + sum(_rule_count(v) for v in fit.values())
    if isinstance(fit, list):
        return sum(_rule_count(v) for v in fit)
    return 0


def validate_payload(payload):
    criteria = payload.criteria
    if payload.catalog.program_key != PROGRAM_KEY or private_metadata(criteria.rules) is None:
        raise HTTPException(422, "Expected a supported working capital program and complete private configuration.")
    if not criteria.rules.get("fit") or criteria.rules.get("unresolved_review_items"):
        raise HTTPException(422, "Published criteria require resolved eligibility rules.")
    reqs = criteria.requirements
    if len({row.requirement_key for row in reqs}) != len(reqs):
        raise HTTPException(422, "Each requirement needs a distinct key.")
    if any(req.visibility != ["underwriter"] for req in reqs):
        raise HTTPException(422, "Private review requirements must use underwriter-only visibility.")
    try:
        validate_rules(criteria.rules, enforce_supported_fields=True)
    except (ProgramRuleError, TypeError, RecursionError, ValidationError):
        raise HTTPException(422, "Invalid eligibility rule structure or field.") from None


async def _current(db, payload):
    # A transaction advisory lock also covers simultaneous creation when no
    # catalog row exists yet. Ordinary edits acquire the same catalog row lock.
    await db.execute(text("SELECT pg_advisory_xact_lock(hashtext(:key))"), {"key": PROGRAM_KEY})
    rows = (await db.execute(select(FundingProgramCatalog).where(or_(
        FundingProgramCatalog.program_key == PROGRAM_KEY,
        FundingProgramCatalog.public_slug == payload.catalog.public_slug,
    )).with_for_update())).scalars().all()
    if len(rows) > 1 or (rows and rows[0].program_key != PROGRAM_KEY):
        raise HTTPException(409, "The requested public program slug is already in use.")
    if not rows:
        return None, None, None, [], []
    row = rows[0]
    if row.status != "active" or row.public_slug != payload.catalog.public_slug:
        raise HTTPException(409, "The program is retired or its public identity differs from the upload.")
    program_ids = [row.id]
    published = (await funding_programs.published_versions_by_program(db, program_ids)).get(row.id)
    terms = (await funding_programs.commercial_terms_by_program(db, program_ids, include_drafts=False)).get(row.id, [])
    scopes = (await funding_programs.scopes_by_program(db, program_ids)).get(row.id, [])
    reqs = (await db.execute(select(AICollectionRequirement).where(
        AICollectionRequirement.playbook_id == published.id
    ))).scalars().all() if published else []
    return row, published, (terms[0] if terms else None), scopes, reqs


async def import_configuration(db: AsyncSession, actor: User, payload: PrivateProgramImport, upload_digest: str, *,
                               publish: bool, expected_criteria_version: int | None, expected_terms_version: int | None,
                               expected_digest: str | None, expected_catalog_digest: str | None, create_only: bool):
    try:
        validate_payload(payload)
        result = await _import_locked(db, actor, payload, upload_digest, publish=publish,
                                      expected_criteria_version=expected_criteria_version, expected_terms_version=expected_terms_version,
                                      expected_digest=expected_digest, expected_catalog_digest=expected_catalog_digest, create_only=create_only)
        if publish:
            await db.commit()
        else:
            await db.rollback()
        return result
    except IntegrityError:
        await db.rollback()
        raise HTTPException(409, "The program changed during import. Preview the file again.") from None
    except HTTPException as exc:
        await db.rollback()
        if not isinstance(exc.detail, str):
            raise HTTPException(exc.status_code, "Program configuration failed validation.") from None
        raise
    except (SQLAlchemyError, ValueError, TypeError):
        await db.rollback()
        # A driver exception can contain the unredacted bound policy document.
        raise HTTPException(500, "Program import could not be completed.") from None


async def _import_locked(db, actor, payload, upload_digest, *, publish, expected_criteria_version,
                         expected_terms_version, expected_digest, expected_catalog_digest, create_only):
    catalog, criteria, terms = payload.catalog, payload.criteria, payload.commercial_terms
    row, current, current_terms, scopes, requirements = await _current(db, payload)
    saved_catalog = _catalog_values(row, scopes) if row else None
    uploaded_catalog = _catalog_values(catalog, catalog.scopes)
    catalog_digest = digest(saved_catalog)
    catalog_changed = uploaded_catalog != saved_catalog
    wanted_name = (criteria.name or catalog.name).strip()
    wanted_description = (criteria.description or catalog.short_description or "").strip() or None
    criteria_changed = (current is None or current.rules != criteria.rules or current.name != wanted_name
                        or current.description != wanted_description or _requirements(requirements) != _requirements(criteria.requirements))
    terms_changed = current_terms is None or _term_values(current_terms) != _term_values(terms)
    prior_version = current.version if current else 0
    prior_terms = current_terms.version if current_terms else 0
    changed = catalog_changed or criteria_changed or terms_changed
    exists = row is not None
    if publish:
        if expected_digest != upload_digest or expected_criteria_version is None or expected_terms_version is None:
            raise HTTPException(409, "Preview the same configuration before publishing.")
        if changed and (expected_criteria_version != prior_version or expected_terms_version != prior_terms
                        or ((exists or expected_catalog_digest is not None) and expected_catalog_digest != catalog_digest)):
            raise HTTPException(409, "The program changed after preview. Preview the file again.")
        if changed and exists and create_only:
            raise HTTPException(409, "This program already exists. Open it in Programs to review changes.")
    if row is None:
        row = await funding_programs.create_program(db, catalog, actor)
    elif catalog_changed:
        row.aliases = uploaded_catalog["aliases"]
        patch = FundingProgramScopePatch(name=catalog.name, short_description=catalog.short_description,
            display_order=catalog.display_order, confirmed=True, reason="Reviewed program configuration import",
            **({"scopes": catalog.scopes} if saved_catalog["scopes"] != uploaded_catalog["scopes"] else {}))
        await funding_programs.update_program(db, row, patch, actor)
    if criteria_changed:
        draft = await funding_programs.create_version(db, row, criteria, actor)
        current = await funding_programs.publish_version(db, row, draft.id, criteria.reason, actor)
    if terms_changed:
        draft = await funding_programs.create_commercial_terms(db, row, terms, actor)
        current_terms = await funding_programs.publish_commercial_terms(db, row, draft.id, terms.reason, actor)
    await db.flush()
    public = next((v for v in await public_catalog(db) if v.program_key == PROGRAM_KEY), None)
    if public:
        exposed = public.model_dump_json()
        private_markers = ("private_working_capital", "source_notes", "review_checks", "financing_industries", "processing_industries")
        confidential_text = [terms.source_reference, *terms.disclosures]
        if (public.commercial_terms is not None or any(key in public.model_dump() for key in ("criteria", "rules", "requirements"))
                or any(marker in exposed for marker in private_markers)
                or any(value and value.strip() and value in exposed for value in confidential_text)):
            raise HTTPException(409, "The public listing would expose internal program configuration.")
    return PrivateProgramImportResult(program_key=PROGRAM_KEY, name=catalog.name,
        criteria_version=current.version if publish else prior_version, terms_version=current_terms.version if publish else prior_terms,
        rule_count=_rule_count(criteria.rules["fit"]), requirement_count=len(criteria.requirements), scope_count=len(catalog.scopes),
        digest=upload_digest, catalog_digest=digest(uploaded_catalog) if publish else catalog_digest,
        exists=exists, published=publish, changed=changed, catalog_changed=catalog_changed,
        criteria_changed=criteria_changed, commercial_terms_changed=terms_changed)
