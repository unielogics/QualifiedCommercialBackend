"""File-scoped, current-source Quidity prefill. Full SSNs never leave this service."""

from __future__ import annotations

import copy
import hashlib
import hmac
import json
import re
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal, InvalidOperation

import jwt
from fastapi import HTTPException
from pydantic import SecretStr
from sqlalchemy import select
from sqlalchemy.orm import undefer

from app.config import get_settings
from app.models.bucket import BucketFileAnalysis
from app.models.client_form import ClientForm
from app.models.secure_ssn import SecureSsn
from app.services import (
    business_profile,
    document_associations,
    financial_workspace,
    quidity_client,
)
from app.services.financial_tax_earnings import entities_match
from app.services.person_names import displayed_person_names, is_person_name_pair
from app.services.re_application_prefill import split_address


def scalar(value):
    return value.get("value") if isinstance(value, dict) and "value" in value else value


def digits(value):
    return re.sub(r"\D", "", str(scalar(value) or ""))


def person_key(first, last):
    return " ".join(re.findall(r"[^\W\d_]+", f"{first} {last}".casefold()))


def person_matches(first, last, observed):
    # A middle name may be printed, but both given name and surname must agree.
    if not is_person_name_pair(first, last):
        return False
    expected = person_key(first, last).split()
    found = person_key(observed, "").split()
    return bool(
        len(expected) >= 2
        and len(found) >= 2
        and expected[0] == found[0]
        and expected[-1] == found[-1]
    )


def at(body, path):
    value = body
    for key in path.split("."):
        try:
            value = value[int(key)] if isinstance(value, list) else value.get(key)
        except (ValueError, IndexError, AttributeError):
            return None
    return value


def put(body, path, value):
    keys = path.split(".")
    for key in keys[:-1]:
        body = body[int(key)] if isinstance(body, list) else body.setdefault(key, {})
    if isinstance(body, list):
        body[int(keys[-1])] = value
    else:
        body[keys[-1]] = value


def missing(value):
    return value is None or value == "" or value == []


def normalized_address(value):
    if isinstance(value, dict):
        result = {
            "line1": scalar(value.get("line1") or value.get("street")),
            "city": scalar(value.get("city")),
            "state": scalar(value.get("state")),
            "zip": scalar(value.get("zip") or value.get("postal_code")),
        }
        if value.get("line2"):
            result["line2"] = scalar(value["line2"])
        return result if all(result.get(k) for k in ("line1", "city", "state", "zip")) else None
    result = split_address(scalar(value))
    return (
        {"line1": result["street"], **{k: result[k] for k in ("city", "state", "zip")}}
        if result
        else None
    )


def entity_type(value):
    key = re.sub(r"[^a-z]", "", str(scalar(value) or "").casefold())
    return {
        "llc": "llc",
        "limitedliabilitycompany": "llc",
        "corporation": "corporation",
        "corporationinc": "corporation",
        "inc": "corporation",
        "incorporated": "corporation",
        "scorporation": "corporation",
        "ccorporation": "corporation",
        "scorp": "corporation",
        "ccorp": "corporation",
        "partnership": "partnership",
        "soleproprietorship": "sole_proprietorship",
        "soleproprietor": "sole_proprietorship",
    }.get(key)


def amount(value):
    try:
        value = Decimal(re.sub(r"[$,\s]", "", str(scalar(value))))
        return float(value) if value.is_finite() and value >= 0 else None
    except (InvalidOperation, TypeError, ValueError):
        return None


def metadata(kind, label, file_id=None):
    return {
        "kind": kind,
        "label": label,
        "requires_review": kind == "document",
        **({"file_id": str(file_id)} if file_id else {}),
    }


@dataclass
class Identifier:
    owner: str
    value: SecretStr = field(repr=False)
    source: dict = field(default_factory=dict)
    proof: dict = field(default_factory=dict, repr=False)


@dataclass
class Prefill:
    draft: dict
    sources: dict = field(default_factory=dict)
    conflicts: list = field(default_factory=list)
    identifiers: list[Identifier] = field(default_factory=list, repr=False)
    authoritative: set[str] = field(default_factory=set, repr=False)

    def offer(self, path, value, source):
        if path in self.authoritative or missing(value):
            return
        if missing(at(self.draft, path)):
            put(self.draft, path, value)
            self.sources[path] = source

    def conflict(self, path):
        if not any(item["field"] == path for item in self.conflicts):
            self.conflicts.append(
                {
                    "field": path,
                    "message": "Matching current sources disagree. Review this field before submission.",
                }
            )


def snapshot_eligible(row, saved):
    if row is None or row.environment != quidity_client.environment():
        return False
    consent = row.consent or {}
    comments = str((saved.get("loan") or {}).get("comments") or "")
    # An explicitly authorized sandbox fiction is a test delivery, never a new application fact.
    return consent.get("source") != "operator_requested_sandbox_test" and not re.search(
        r"\bsynthetic\b|\bsandbox test\b", comments, re.I
    )


async def current_sources(db, profile):
    files = await financial_workspace.filter_current_files(
        db, await financial_workspace.source_files_for_profile(db, profile)
    )
    by_id = {
        file.id: file
        for file in files
        if file.deleted_at is None
        and file.status == "uploaded"
        and re.fullmatch(r"[a-fA-F0-9]{64}", file.content_hash or "")
    }
    if not by_id:
        return []
    analyses = list(
        await db.scalars(
            select(BucketFileAnalysis)
            .where(BucketFileAnalysis.bucket_file_id.in_(by_id))
            .order_by(
                BucketFileAnalysis.analysis_version.desc(),
                BucketFileAnalysis.created_at.desc(),
                BucketFileAnalysis.id.desc(),
            )
        )
    )
    latest = {}
    for row in analyses:
        file = by_id[row.bucket_file_id]
        if row.content_hash == file.content_hash:
            latest.setdefault(file.id, row)
    associations = await document_associations.load_context(db, profile, files, latest)
    return [
        (by_id[identifier], row)
        for identifier, row in latest.items()
        if row.status == "completed"
        and row.bucket_id == by_id[identifier].bucket_id
        and not document_associations.source_excluded(associations.get(str(identifier)))
    ]


def business_identity(analysis):
    data = analysis.analysis or {}
    facts = data.get("key_facts") or {}
    profile = data.get("profile_facts") or {}
    name = (
        facts.get("merchant_legal_name")
        or facts.get("business_name")
        or facts.get("entity_name")
        or facts.get("entity")
        or profile.get("legal_entity_name")
    )
    ein = facts.get("business_ein") or facts.get("ein") or profile.get("business_ein")
    return scalar(name), digits(ein), facts


def document_fields(expected, ein, sources, result):
    eligible = []
    offers = {}

    def offer(path, value, file):
        if not missing(value):
            offers.setdefault(path, []).append(
                (value, metadata("document", "Matching uploaded document", file.id))
            )

    for file, analysis in sources:
        name, observed_ein, facts = business_identity(analysis)
        if (
            not expected
            or not entities_match(expected, name)
            or (ein and observed_ein and observed_ein != ein)
        ):
            continue
        eligible.append((file, analysis, facts, observed_ein))
        offer(
            "business.entity_type",
            entity_type(
                facts.get("entity_type")
                or (analysis.analysis or {}).get("profile_facts", {}).get("entity_type")
            ),
            file,
        )
        address = normalized_address(facts.get("merchant_address") or facts.get("business_address"))
        if address:
            for key, value in address.items():
                offer("business.address." + key, value, file)
        offer(
            "business.phone",
            scalar(facts.get("business_phone") or facts.get("merchant_phone")),
            file,
        )
        offer(
            "business.email",
            scalar(facts.get("business_email") or facts.get("merchant_email")),
            file,
        )
    # Revenue is a labeled reported annual amount from the newest matching tax year,
    # never a bank-deposit sum or an unlabeled annualization.
    tax = []
    for file, analysis, facts, observed_ein in eligible:
        if analysis.classification != "tax_return" or not ein or observed_ein != ein:
            continue
        year = str(scalar(facts.get("tax_year")) or "")
        revenue = amount(facts.get("gross_receipts") or facts.get("gross_receipts_or_sales"))
        if (
            re.fullmatch(r"(?:19|20)\d{2}", year)
            and int(year) <= date.today().year - 1
            and revenue is not None
        ):
            tax.append((int(year), file, revenue))
    if tax:
        newest = max(item[0] for item in tax)
        for year, file, revenue in tax:
            if year == newest:
                offer("loan.annual_revenue", revenue, file)
    for path, candidates in offers.items():
        unique = {
            json.dumps(value, sort_keys=True): (value, source) for value, source in candidates
        }
        existing = at(result.draft, path)
        if len(unique) > 1:
            result.conflict(path)
        elif unique:
            value, source = next(iter(unique.values()))
            if (
                not missing(existing)
                and str(existing).strip().casefold() != str(value).strip().casefold()
            ):
                result.conflict(path)
            else:
                result.offer(path, value, source)
    return eligible


def document_identifiers(result, eligible, ein):
    people = result.draft["owners"]
    for owner in people:
        owner_key = person_key(owner.get("first_name"), owner.get("last_name"))
        for file, analysis, facts, observed_ein in eligible:
            observed_name = scalar(facts.get("guarantor_name"))
            if (
                sum(
                    person_matches(item.get("first_name"), item.get("last_name"), observed_name)
                    for item in people
                )
                != 1
            ):
                continue
            if getattr(analysis, "confidence", None) == "low":
                continue
            value = digits(facts.get("guarantor_ssn"))
            if (
                len(value) != 9
                or not ein
                or observed_ein != ein
                or not person_matches(
                    owner.get("first_name"), owner.get("last_name"), observed_name
                )
            ):
                continue
            corroborating = []
            for tax_file, tax_analysis, tax, tax_ein in eligible:
                last4 = digits(tax.get("shareholder_ssn_last4"))
                name = scalar(tax.get("shareholder_name") or tax.get("owner_name"))
                if (
                    tax_analysis.classification == "tax_return"
                    and tax_ein == ein
                    and len(last4) == 4
                    and value.endswith(last4)
                    and (
                        person_matches(owner.get("first_name"), owner.get("last_name"), name)
                        if name
                        else len(people) == 1
                    )
                ):
                    corroborating.append(
                        {
                            "file_id": str(tax_file.id),
                            "hash": tax_file.content_hash,
                            "analysis_id": str(tax_analysis.id),
                        }
                    )
            if not corroborating:
                continue
            result.identifiers.append(
                Identifier(
                    owner_key,
                    SecretStr(value),
                    metadata(
                        "document",
                        "Owner identity matched across current contract and tax return",
                        file.id,
                    ),
                    {
                        "kind": "document",
                        "file_id": str(file.id),
                        "hash": file.content_hash,
                        "analysis_id": str(analysis.id),
                        "corroboration": corroborating,
                    },
                )
            )


def owner_document_fields(result, sources, eligible):
    from app.schemas.quidity_submission import Owner

    offers = {}
    for index, owner in enumerate(result.draft["owners"]):
        for file, analysis in sources:
            facts = (analysis.analysis or {}).get("key_facts") or {}
            contract = any(item[0].id == file.id for item in eligible)
            if contract:
                name = scalar(facts.get("guarantor_name"))
                birth = scalar(facts.get("guarantor_date_of_birth") or facts.get("guarantor_dob"))
                address = facts.get("guarantor_home_address") or facts.get("guarantor_address")
            elif analysis.classification == "identity":
                name = scalar(
                    facts.get("full_name") or facts.get("name") or facts.get("owner_name")
                )
                birth = scalar(facts.get("date_of_birth") or facts.get("dob"))
                address = facts.get("home_address") or facts.get("address")
            else:
                continue
            if (
                not person_matches(owner.get("first_name"), owner.get("last_name"), name)
                or sum(
                    person_matches(item.get("first_name"), item.get("last_name"), name)
                    for item in result.draft["owners"]
                )
                != 1
            ):
                continue
            source = metadata("document", "Named owner on current identity document", file.id)
            try:
                born = date.fromisoformat(str(birth))
            except (ValueError, TypeError):
                try:
                    born = datetime.strptime(str(birth), "%m/%d/%Y").date()
                except (ValueError, TypeError):
                    born = None
            if born is not None:
                try:
                    Owner.adult(born)
                except ValueError:
                    born = None
            if born is not None:
                offers.setdefault(f"owners.{index}.date_of_birth", []).append(
                    (born.isoformat(), source)
                )
                if owner.get("date_of_birth") and owner["date_of_birth"] != born.isoformat():
                    result.conflict(f"owners.{index}.date_of_birth")
                    continue  # A conflicting birth date cannot establish this owner's address.
            resolved = normalized_address(address)
            if resolved:
                for key, value in resolved.items():
                    offers.setdefault(f"owners.{index}.home_address.{key}", []).append(
                        (value, source)
                    )
    for path, candidates in offers.items():
        unique = {str(value): (value, source) for value, source in candidates}
        if len(unique) != 1:
            result.conflict(path)
            continue
        value, source = next(iter(unique.values()))
        current = at(result.draft, path)
        if not missing(current) and current != value:
            result.conflict(path)
        else:
            result.offer(path, value, source)


def restore_working_capture(result, row, saved, *, ein_blocked=False):
    """Keep explicit pending drawer edits until their canonical source is edited."""
    baseline = (saved or {}).get("_canonical_baseline")
    if not (
        row
        and row.status == "pending_completion"
        and row.attempts == 0
        and (row.consent or {}).get("source") == "underwriting_action"
        and isinstance(baseline, dict)
        and snapshot_eligible(row, saved)
    ):
        return
    source = metadata("snapshot", "Saved working application")

    def overlay(current, previous, captured, prefix):
        for key, value in captured.items():
            path = prefix + "." + key
            if key in {"ssn", "ssn_ref"} or (ein_blocked and path == "business.tax_id"):
                continue
            if isinstance(value, dict):
                child = current.setdefault(key, {})
                if isinstance(child, dict):
                    overlay(child, previous.get(key) or {}, value, path)
            elif current.get(key) == previous.get(key):
                current[key] = copy.deepcopy(value)
                result.sources[path] = source
            else:
                result.authoritative.add(path)

    for section in ("business", "contact", "loan"):
        overlay(
            result.draft[section], baseline.get(section) or {}, saved.get(section) or {}, section
        )
    existing, prior = result.draft["owners"], baseline.get("owners") or []

    def identity(item):
        return item.get("owner_id") or person_key(item.get("first_name"), item.get("last_name"))

    if [identity(item) for item in existing] != [identity(item) for item in prior]:
        return  # Membership changes, including archival, invalidate the captured owner list.
    working = []
    for index, captured in enumerate(saved.get("owners") or []):
        key = person_key(captured.get("first_name"), captured.get("last_name"))
        matches = [
            (current, before)
            for current, before in zip(existing, prior, strict=True)
            if person_key(before.get("first_name"), before.get("last_name")) == key
        ]
        if len(matches) == 1:
            current, before = matches[0]
            owner = copy.deepcopy(current)
            overlay(owner, before, captured, f"owners.{index}")
        elif not matches:
            owner = {
                key: copy.deepcopy(value)
                for key, value in captured.items()
                if key not in {"ssn", "ssn_ref"}
            }
        else:
            return
        working.append(owner)
    result.draft["owners"] = working
    if "sole_twenty_percent_owner" in saved:
        result.draft["sole_twenty_percent_owner"] = saved["sole_twenty_percent_owner"]


async def derive(db, profile, draft, *, row=None, saved=None, canonical_only=False):
    from app.services import application_profiles

    result = Prefill(copy.deepcopy(draft))
    ein_conflict = result.draft.pop("_ein_conflict", False)
    ein_cleared = result.draft.pop("_ein_explicitly_cleared", False)
    if ein_conflict:
        result.conflicts.append(
            {
                "field": "business.tax_id",
                "message": "Current business EIN sources conflict. Confirm the EIN before submission.",
            }
        )
    result.draft["business"]["entity_type"] = entity_type(
        result.draft["business"].get("entity_type")
    ) or result.draft["business"].get("entity_type")
    base = metadata("application", "Current application")

    def mark(value, prefix=""):
        if isinstance(value, dict):
            for key, item in value.items():
                mark(item, f"{prefix}.{key}" if prefix else key)
        elif isinstance(value, list):
            for index, item in enumerate(value):
                mark(item, f"{prefix}.{index}")
        elif not missing(value):
            result.sources[prefix] = base

    mark(result.draft)
    intake = None
    if profile.intake_id:
        from app.models.public_underwriting_intake import PublicUnderwritingIntake

        intake = await db.get(PublicUnderwritingIntake, profile.intake_id)
    declared = business_profile.of_intake(intake) if intake else {}
    for key in ("street", "city", "state", "zip"):
        result.offer(
            "business.address." + ("line1" if key == "street" else key), declared.get(key), base
        )
    result.offer("business.phone", declared.get("business_phone"), base)
    form = await db.scalar(
        select(ClientForm).where(
            ClientForm.profile_id == profile.id, ClientForm.kind == "re_application"
        )
    )
    answers = form.answers or {} if form else {}
    for key, target in {
        "entity.legal_name": "business.legal_name",
        "entity.entity_type": "business.entity_type",
        "entity.email": "business.email",
        "entity.phone": "business.phone",
        "entity.street": "business.address.line1",
        "entity.city": "business.address.city",
        "entity.state": "business.address.state",
        "entity.zip": "business.address.zip",
    }.items():
        value = (
            entity_type(answers[key])
            if key.endswith("entity_type") and key in answers
            else answers.get(key)
        )
        if not missing(value):
            put(result.draft, target, value)
            result.sources[target] = base
    desk = (getattr(intake, "intake_state", None) or {}).get("desk_facts") or {} if intake else {}
    for key, target in {
        "business_street": "business.address.line1",
        "business_city": "business.address.city",
        "business_state": "business.address.state",
        "business_zip": "business.address.zip",
        "business_phone": "business.phone",
    }.items():
        if key in desk and not missing(desk[key]):
            put(result.draft, target, desk[key])
            result.sources[target] = base
    owners = await application_profiles.owner_rows(db, profile)
    ordered = sorted(owners, key=lambda value: not bool(value.is_primary))
    # The caller's canonical owner list uses this same primary-first ordering.
    for index, owner in enumerate(ordered):
        if index >= len(result.draft["owners"]):
            break
        status = (
            {"label": "Credit activity recorded", "tone": "info"}
            if owner.credit_pulled_at is not None
            else (
                {"label": "Authorization link available", "tone": "warning"}
                if owner.has_invite
                else None
            )
        )
        result.draft["owners"][index]["credit_collection"] = status
    if canonical_only:
        return result
    restore_working_capture(result, row, saved, ein_blocked=ein_conflict or ein_cleared)
    # An encrypted public application is the current home for protected identity,
    # but never overrides later canonical amount, ownership or business edits.
    same_business = missing(result.draft["business"].get("legal_name")) or entities_match(
        result.draft["business"].get("legal_name"),
        (saved or {}).get("business", {}).get("legal_name"),
    )
    if saved and snapshot_eligible(row, saved) and same_business:
        source = metadata("snapshot", "Saved encrypted application")
        if not result.draft["owners"]:
            from app.models.application_profile import ApplicationOwner

            any_owner = await db.scalar(
                select(ApplicationOwner.id)
                .where(ApplicationOwner.profile_id == profile.id)
                .limit(1)
            )
            if any_owner is None and not profile.dealer_id:
                # A typed encrypted manual capture may precede canonical owner
                # provisioning. An archived owner is never resurrected this way.
                result.draft["owners"] = [
                    {key: copy.deepcopy(value) for key, value in item.items() if key != "ssn"}
                    for item in saved.get("owners", [])
                ]
        for section in ("business", "contact", "loan"):

            def fill(value, prefix):
                for key, item in value.items():
                    path = prefix + "." + key
                    if path == "business.tax_id" and (ein_conflict or ein_cleared):
                        continue
                    if path == "business.address.line2" and item:
                        current_address = result.draft["business"]["address"]
                        original_address = saved.get("business", {}).get("address", {})
                        same_location = all(
                            current_address.get(part) == original_address.get(part)
                            for part in ("city", "state", "zip")
                        )
                        combined = ", ".join(
                            part for part in (original_address.get("line1"), item) if part
                        )
                        if (
                            same_location
                            and current_address.get("line1") == combined
                            and not current_address.get("line2")
                        ):
                            # The ordinary company profile stores one street field.
                            # Restore the equivalent two-line address without doubling the unit.
                            current_address["line1"] = original_address.get("line1")
                        elif not same_location or current_address.get(
                            "line1"
                        ) != original_address.get("line1"):
                            continue
                    if isinstance(item, dict):
                        fill(item, path)
                    else:
                        result.offer(path, item, source)

            fill(saved.get(section) or {}, section)
        for owner in result.draft["owners"]:
            matches = [
                item
                for item in saved.get("owners", [])
                if person_key(owner.get("first_name"), owner.get("last_name"))
                == person_key(item.get("first_name"), item.get("last_name"))
            ]
            if len(matches) != 1:
                continue
            known = matches[0]
            index = result.draft["owners"].index(owner)
            if (
                owner.get("date_of_birth")
                and known.get("date_of_birth")
                and owner["date_of_birth"] != known["date_of_birth"]
            ):
                result.conflict(f"owners.{index}.date_of_birth")
                continue
            for key in ("date_of_birth", "email", "phone"):
                result.offer(f"owners.{index}.{key}", known.get(key), source)
            for key, value in (known.get("home_address") or {}).items():
                result.offer(f"owners.{index}.home_address.{key}", value, source)
            value = digits(known.get("ssn"))
            if len(value) == 9:
                result.identifiers.append(
                    Identifier(
                        person_key(owner.get("first_name"), owner.get("last_name")),
                        SecretStr(value),
                        source,
                        {
                            "kind": "snapshot",
                            "submission_id": str(row.id),
                            "payload_hash": row.payload_hash,
                            "environment": row.environment,
                        },
                    )
                )
    expected = await document_associations.expected_business(db, profile) or result.draft[
        "business"
    ].get("legal_name")
    ein = digits(result.draft["business"].get("tax_id"))
    sources = await current_sources(db, profile)
    eligible = document_fields(expected, ein, sources, result)
    owner_document_fields(result, sources, eligible)
    document_identifiers(result, eligible, ein)
    contact_fallback = {
        **base,
        "label": "Application contact; confirm business use",
        "requires_review": True,
    }
    result.offer("business.phone", result.draft["contact"].get("phone"), contact_fallback)
    contact_email = next(
        (owner.get("email") for owner in result.draft["owners"] if owner.get("email")), None
    )
    result.offer("business.email", contact_email, contact_fallback)
    secure = list(
        await db.scalars(
            select(SecureSsn)
            .options(undefer(SecureSsn.ciphertext))
            .where(SecureSsn.profile_id == profile.id)
        )
    )
    from app.services import secure_ssns

    for owner in result.draft["owners"]:
        matches = [
            item
            for item in secure
            if person_matches(owner.get("first_name"), owner.get("last_name"), item.person_name)
        ]
        if len(matches) != 1:
            continue
        entry = matches[0]
        if (
            sum(
                person_matches(item.get("first_name"), item.get("last_name"), entry.person_name)
                for item in result.draft["owners"]
            )
            != 1
        ):
            continue
        # Existing encrypted identifiers are decrypted only in this trusted service.
        import asyncio

        cipher = await asyncio.to_thread(secure_ssns._file_cipher, profile.id, create=False)
        value = cipher.decrypt(
            entry.ciphertext[:12], entry.ciphertext[12:], secure_ssns._context(profile.id, entry.id)
        ).decode("ascii")
        result.identifiers.append(
            Identifier(
                person_key(owner.get("first_name"), owner.get("last_name")),
                SecretStr(value),
                metadata("secure_identifier", "Protected owner identifier on this file"),
                {
                    "kind": "secure_identifier",
                    "entry_id": str(entry.id),
                    "ciphertext_hash": hashlib.sha256(entry.ciphertext).hexdigest(),
                },
            )
        )
    people = result.draft["owners"]
    shares = [amount(owner.get("ownership_percentage")) for owner in people]
    if (
        people
        and all(value is not None and value > 0 for value in shares)
        and sum(Decimal(str(value)) for value in shares) == 100
    ):
        result.draft["sole_twenty_percent_owner"] = shares[0] >= 20 and all(
            value < 20 for value in shares[1:]
        )
        result.sources["sole_twenty_percent_owner"] = base
    for candidate in result.identifiers:
        matches = [
            owner
            for owner in people
            if person_key(owner.get("first_name"), owner.get("last_name")) == candidate.owner
        ]
        if len(matches) == 1 and matches[0].get("owner_id"):
            candidate.proof["canonical_owner_id"] = matches[0]["owner_id"]
    return result


def capture_fields(draft):
    values = copy.deepcopy(draft)
    for owner in values.get("owners", []):
        for key in (
            "ssn_on_file",
            "ssn_needs_entry",
            "ssn_last_four",
            "credit_collection",
            "owner_id",
        ):
            owner.pop(key, None)
        for key in ("ssn", "ssn_ref", "date_of_birth"):
            if missing(owner.get(key)):
                owner.pop(key, None)
    return values


def signing_key():
    settings = get_settings()
    key = settings.resource_token_secret or settings.clerk_secret_key
    if not key:
        raise HTTPException(503, "Protected identity references are temporarily unavailable.")
    return key


def fingerprint(candidate):
    content = json.dumps(
        {
            "proof": candidate.proof,
            "owner": candidate.owner,
            "value": candidate.value.get_secret_value(),
        },
        sort_keys=True,
        separators=(",", ":"),
    )
    return hmac.new(
        signing_key().encode(), b"quidity-prefill-v1:" + content.encode(), hashlib.sha256
    ).hexdigest()


def selected_identifiers(result):
    selected = {}
    for index, owner in enumerate(result.draft["owners"]):
        if not is_person_name_pair(owner.get("first_name"), owner.get("last_name")):
            continue
        key = person_key(owner.get("first_name"), owner.get("last_name"))
        matches = [value for value in result.identifiers if value.owner == key]
        if f"owners.{index}.date_of_birth" in result.authoritative or any(
            item["field"] == f"owners.{index}.date_of_birth" for item in result.conflicts
        ):
            result.conflict(f"owners.{index}.ssn")
            continue
        duplicate_names = (
            sum(
                person_key(item.get("first_name"), item.get("last_name")) == key
                for item in result.draft["owners"]
            )
            != 1
        )
        if duplicate_names or len({item.value.get_secret_value() for item in matches}) > 1:
            result.conflict(f"owners.{index}.ssn")
            continue
        if matches:
            selected[key] = matches[0]
    return selected


def attach_references(profile, result):
    # Only project the editable draft. Keep source matching and signed history intact.
    for person in [result.draft["contact"], *result.draft["owners"]]:
        person["first_name"], person["last_name"] = displayed_person_names(
            person.get("first_name"), person.get("last_name")
        )
    selected = selected_identifiers(result)
    for index, owner in enumerate(result.draft["owners"]):
        key = person_key(owner.get("first_name"), owner.get("last_name"))
        candidate = selected.get(key)
        owner.update(
            ssn="",
            ssn_on_file=bool(candidate),
            ssn_needs_entry=not bool(candidate),
            ssn_last_four=None,
            ssn_ref=None,
        )
        if candidate:
            owner["ssn_last_four"] = candidate.value.get_secret_value()[-4:]
            owner["ssn_ref"] = jwt.encode(
                {
                    "iss": "qc-quidity-prefill",
                    "aud": "quidity",
                    "sub": str(profile.id),
                    "owner": key,
                    "environment": quidity_client.environment(),
                    "fingerprint": fingerprint(candidate),
                    "exp": datetime.now(UTC) + timedelta(minutes=15),
                },
                signing_key(),
                algorithm="HS256",
            )
            result.sources[f"owners.{index}.ssn"] = candidate.source
    return result


def resolve_references(profile, application, result):
    selected = selected_identifiers(result)
    values = application.wire()
    for index, owner in enumerate(application.owners):
        key = person_key(owner.first_name, owner.last_name)
        known = [
            item
            for item in result.draft["owners"]
            if person_key(item.get("first_name"), item.get("last_name")) == key
        ]
        current = known[0] if len(known) == 1 else None
        candidate = selected.get(key)
        known_birth = current.get("date_of_birth") if current else None
        if index > 0 and owner.date_of_birth is None and known_birth:
            values["owners"][index]["date_of_birth"] = known_birth
        if owner.ssn is not None:
            continue
        birth_conflict = (
            owner.date_of_birth is not None
            and known_birth
            and owner.date_of_birth.isoformat() != known_birth
        )
        if not owner.ssn_ref:
            # Hidden co-owner identity fields need not be typed twice when the
            # same current file already establishes them. Unknown stays unknown.
            if index > 0 and candidate is not None and not birth_conflict:
                values["owners"][index]["ssn"] = candidate.value.get_secret_value()
            continue
        try:
            claims = jwt.decode(
                owner.ssn_ref,
                signing_key(),
                algorithms=["HS256"],
                issuer="qc-quidity-prefill",
                audience="quidity",
            )
            if (
                claims.get("sub") != str(profile.id)
                or claims.get("owner") != key
                or claims.get("environment") != quidity_client.environment()
                or candidate is None
                or birth_conflict
                or not hmac.compare_digest(claims.get("fingerprint", ""), fingerprint(candidate))
            ):
                raise ValueError
        except (jwt.PyJWTError, ValueError, TypeError):
            raise HTTPException(
                409,
                "A protected identity reference changed or expired. Reload this file before submitting.",
            ) from None
        values["owners"][index]["ssn"] = candidate.value.get_secret_value()
    from app.schemas.quidity_submission import QuidityCapture

    return QuidityCapture.model_validate(values)
