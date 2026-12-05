"""Read-only working fee and closing projections. Never payment authority."""
from copy import deepcopy
from dataclasses import dataclass, field
from decimal import Decimal
from types import SimpleNamespace
from uuid import UUID

from sqlalchemy import LargeBinary, or_, select
from sqlalchemy.orm import defer, load_only

from app.dealer_os.models import DealerBusiness
from app.models.application_profile import ApplicationProgramSelection
from app.models.application_terms import ApplicationTermSheet
from app.models.coverage_closing import CoverageClosing
from app.models.funding_program import FundingProgramCatalog, FundingProgramCommercialTerms
from app.models.loan import Loan
from app.models.payments import ActualFundingConfirmation
from app.models.production_package import ProductionPackage, ProductionTermSheet
from app.models.public_underwriting_intake import PublicUnderwritingIntake
from app.schemas.fee_economics import ClosingMilestone, ProjectedFeeEconomics
from app.services.deal_budget import money, number
from app.services.fee_economics import pricing_loan_amount, projection
from app.services.fee_pricing_policy import default_origination, seed_default_origination
from app.services.funding_requests import current_for_profile, intake_requested_amount
from app.services.loan_dates import as_date as parse_date

CLIENT = "application_term_sheet"
PRODUCTION = "production_term_sheet"


def as_date(value):
    try:
        return parse_date(value)
    except (ValueError, TypeError, OverflowError):
        return None


@dataclass
class Context:
    sheets: dict = field(default_factory=dict)
    facilities: list = field(default_factory=list)
    confirmations: list = field(default_factory=list)
    packages: dict = field(default_factory=dict)
    program_keys: list = field(default_factory=list)
    requested_amount: object = None
    requested_source: str = "unavailable"
    loan: object = None
    dealer: object = None
    intake: object = None
    policies: dict = field(default_factory=dict)


def _without_binary(model):
    return [defer(getattr(model, column.key)) for column in model.__table__.columns if isinstance(column.type, LargeBinary)]


async def bulk_contexts(db, profiles):
    """Fixed-size query set for a page/list, with no PDFs, cockpit loads or writes."""
    profiles = {profile.id: profile for profile in profiles}
    result = {key: Context() for key in profiles}
    if not profiles:
        return result
    ids = list(profiles)
    facilities = (await db.execute(select(CoverageClosing).where(CoverageClosing.profile_id.in_(ids)))).scalars().all()
    references = set()
    for profile in profiles.values():
        for raw in ((getattr(profile, "financial_plan", None) or {}).get("terms_ref"), getattr(profile, "accepted_terms_ref", None)):
            parsed = _reference(raw)
            if parsed:
                references.add(parsed[1])
    for row in facilities:
        result[row.profile_id].facilities.append(row)
        references.add(row.term_sheet_id)
        if getattr(row, "servicing_agreement_id", None):
            references.add(row.servicing_agreement_id)
    for kind, model, current in ((CLIENT, ApplicationTermSheet, ApplicationTermSheet.is_current.is_(True)),
                                 (PRODUCTION, ProductionTermSheet, ProductionTermSheet.status == "current")):
        rows = (await db.execute(select(model).where(model.profile_id.in_(ids), or_(current, model.id.in_(references)))
            .options(*_without_binary(model)))).scalars().all()
        for row in rows:
            result[row.profile_id].sheets[(kind, row.id, row.version)] = row
    confirmations = (await db.execute(select(ActualFundingConfirmation).where(
        ActualFundingConfirmation.application_profile_id.in_(ids)).options(load_only(
            ActualFundingConfirmation.id, ActualFundingConfirmation.application_profile_id, ActualFundingConfirmation.version,
            ActualFundingConfirmation.actual_funding_date, ActualFundingConfirmation.actual_funded_amount,
            ActualFundingConfirmation.funding_party_name, ActualFundingConfirmation.production_package_id,
            ActualFundingConfirmation.confirmed_at, ActualFundingConfirmation.superseded_at)))).scalars().all()
    for row in confirmations:
        result[row.application_profile_id].confirmations.append(row)
    package_ids = {row.production_package_id for row in confirmations if row.production_package_id}
    if package_ids:
        packages = (await db.execute(select(ProductionPackage.id, ProductionPackage.profile_id, ProductionPackage.term_sheet_id)
            .where(ProductionPackage.id.in_(package_ids)))).all()
        for row in packages:
            result[row.profile_id].packages[row.id] = row.term_sheet_id
    for profile_id, key in (await db.execute(select(ApplicationProgramSelection.profile_id, ApplicationProgramSelection.program_key)
        .where(ApplicationProgramSelection.profile_id.in_(ids), ApplicationProgramSelection.removed_at.is_(None)))).all():
        result[profile_id].program_keys.append(key)
    program_keys = {key for ctx in result.values() for key in ctx.program_keys}
    program_keys |= {getattr(sheet, "program_key", None) for ctx in result.values() for sheet in ctx.sheets.values()} - {None}
    policies = await _policies(db, program_keys)
    for ctx in result.values():
        ctx.policies = policies
    dealers = await _rows(db, DealerBusiness, {getattr(p, "dealer_id", None) for p in profiles.values()})
    intake_ids = {getattr(p, "intake_id", None) for p in profiles.values()} | {getattr(d, "handoff_intake_id", None) for d in dealers.values()}
    intakes = await _rows(db, PublicUnderwritingIntake, intake_ids)
    loans = await _rows(db, Loan, {getattr(p, "loan_id", None) for p in profiles.values()})
    for profile in profiles.values():
        ctx = result[profile.id]
        ctx.loan = loans.get(getattr(profile, "loan_id", None))
        corrected = current_for_profile(profile)
        dealer = dealers.get(getattr(profile, "dealer_id", None))
        intake = intakes.get(getattr(profile, "intake_id", None) or getattr(dealer, "handoff_intake_id", None))
        ctx.intake, ctx.dealer = intake, dealer
        choices = [(corrected, "current_funding_request"),
            (intake_requested_amount(intake) if intake else None, "intake_request"),
            (getattr(dealer, "client_requested_amount", None), "dealer_request"),
            (getattr(dealer, "funding_goal", None), "dealer_request"),
            (getattr(ctx.loan, "amount", None), "loan_amount")]
        ctx.requested_amount, ctx.requested_source = next(((number(value), source) for value, source in choices if number(value) is not None), (None, "unavailable"))
    return result


async def _rows(db, model, ids):
    ids = ids - {None}
    return {row.id: row for row in (await db.execute(select(model).where(model.id.in_(ids)))).scalars().all()} if ids else {}


async def _policies(db, keys):
    if not keys:
        return {}
    rows = (await db.execute(select(FundingProgramCatalog.program_key, FundingProgramCommercialTerms.qc_fee_default_percent,
        FundingProgramCommercialTerms.qc_fee_cap_percent).join(FundingProgramCommercialTerms,
        FundingProgramCommercialTerms.program_id == FundingProgramCatalog.id).where(
        FundingProgramCatalog.program_key.in_(keys), FundingProgramCommercialTerms.status == "published"))).all()
    return {row.program_key: row for row in rows}


def _reference(raw):
    if not isinstance(raw, dict):
        return None
    kind = CLIENT if raw.get("kind") == "client_terms" else raw.get("kind")
    identity = raw.get("id") or raw.get("term_sheet_id")
    version = raw.get("version") or raw.get("term_sheet_version")
    try:
        return (kind, UUID(str(identity)), int(version)) if kind in {CLIENT, PRODUCTION} and not isinstance(version, bool) and version is not None else None
    except (ValueError, TypeError):
        return None


def _current(kind, sheet):
    return bool(sheet.is_current) if kind == CLIENT else sheet.status == "current"


def _facility_ref(row):
    return row.term_kind, row.term_sheet_id, row.term_sheet_version


def _reference_dto(ref, facility=None):
    return {"term_kind": ref[0], "term_sheet_id": str(ref[1]), "term_sheet_version": ref[2],
        "facility_id": str(facility.id) if facility else None} if ref else None


def _current_identity(profile, ctx):
    plan = getattr(profile, "financial_plan", None) or {}
    ref = _reference(plan.get("terms_ref"))
    manual = number(plan.get("new_payment_monthly"))
    working = number(plan.get("new_loan_amount")) is not None or (plan.get("new_payment_source") == "manual" and manual is not None and manual >= 0)
    aliases = {(PRODUCTION, row.servicing_agreement_id, row.servicing_agreement_version): row
        for row in ctx.facilities if getattr(row, "servicing_agreement_id", None) and getattr(row, "servicing_agreement_version", None)}
    alias_ids = {row.servicing_agreement_id for row in ctx.facilities if getattr(row, "servicing_agreement_id", None)}
    if ref and ref[0] == PRODUCTION and ref[1] in alias_ids and ref not in aliases:
        return None, True, True
    if ref in aliases:
        linked = aliases[ref]
        if linked.refinanced_by_id or linked.status != "closed":
            return None, True, True
        ref = _facility_ref(linked)
    current = [(key, row) for key, row in ctx.sheets.items() if _current(key[0], row) and not (key[0] == PRODUCTION and key[1] in alias_ids)]
    closed = {_facility_ref(row) for row in ctx.facilities if row.status == "closed"}
    if ref and ref in ctx.sheets and _current(ref[0], ctx.sheets[ref]):
        if ref in closed and not working and any(key not in closed for key, _ in current):
            return None, False, True
        differs = working and number(plan.get("new_loan_amount")) != _term_amount(ref, ctx.sheets[ref])
        return ref, working, differs
    # Explicit stale/unresolved references and manual proposals cannot adopt
    # historical funding from the same profile as their current financing.
    if ref or working:
        return None, True, bool(ref)
    cleared = bool(plan.get("updated_at"))
    unclosed = [(key, row) for key, row in current if key not in closed]
    if unclosed and not cleared:
        return _choose_current(unclosed), True, False
    if unclosed:
        return None, False, True
    accepted = _reference(getattr(profile, "accepted_terms_ref", None))
    if accepted and accepted[0] == PRODUCTION and accepted[1] in alias_ids and accepted not in aliases:
        return None, False, True
    if accepted in aliases:
        linked = aliases[accepted]
        if linked.refinanced_by_id or linked.status != "closed":
            return None, False, True
        accepted = _facility_ref(linked)
    if accepted and accepted in ctx.sheets:
        return accepted, False, False
    candidates = [key for key, _ in current if key in closed]
    if len(candidates) == 1:
        return candidates[0], False, False
    return None, False, bool(ref)


def _choose_current(rows):
    if not rows:
        return None
    # The same priority used by the cockpit, without loading it. An explicit
    # plan reference above wins over either family.
    production = [(key, row) for key, row in rows if key[0] == PRODUCTION]
    return max(production or rows, key=lambda item: (item[1].version, str(item[1].id)))[0]


def _valid_confirmation(profile, facility, ctx):
    if not facility or facility.status != "closed" or facility.refinanced_by_id or not facility.funding_confirmation_id:
        return None
    confirmation = next((row for row in ctx.confirmations if row.id == facility.funding_confirmation_id), None)
    if (not confirmation or confirmation.application_profile_id != profile.id or confirmation.actual_funding_date != facility.closing_date
            or number(confirmation.actual_funded_amount) != number((facility.terms or {}).get("amount"))
            or (confirmation.funding_party_name or "").strip().casefold() != (facility.creditor_name or "").strip().casefold()):
        return None
    if confirmation.superseded_at:
        newer = [row for row in ctx.confirmations if row.version > confirmation.version]
        assigned = {row.funding_confirmation_id for row in ctx.facilities if row.status == "closed" and row.id != facility.id}
        if not newer or any(row.id not in assigned for row in newer):
            return None
    return confirmation


def _funding(profile, ctx, ref, active, unresolved):
    known_owners = [row for row in ctx.facilities if ref and row.term_kind == ref[0] and row.term_sheet_id == ref[1]]
    facility = next((row for row in ctx.facilities if _facility_ref(row) == ref and not row.refinanced_by_id), None) if ref else None
    if not active and not unresolved:
        owned = _valid_confirmation(profile, facility, ctx)
        if owned:
            return owned, facility
        # An exact current production package can identify a legacy attestation.
        if ref and ref[0] == PRODUCTION and not known_owners:
            matched = [row for row in ctx.confirmations if row.superseded_at is None and ctx.packages.get(row.production_package_id) == ref[1]]
            if len(matched) == 1:
                return matched[0], facility
        # Unbound manual confirmations carry no term identity. They are safe
        # only for an otherwise completed, unambiguous legacy file.
        if ref is None and not ctx.facilities and getattr(profile, "underwriting_status", None) == "closed_won":
            matched = [row for row in ctx.confirmations if row.superseded_at is None]
            if len(matched) == 1:
                return matched[0], None
    return None, facility


def _term_amount(ref, sheet):
    if sheet is None:
        return None
    if ref[0] == CLIENT:
        return number(sheet.amount)
    extra = sheet.extra or {}
    if extra.get("repayment_config") is not None or extra.get("combined_funded_principal_v1") is True:
        from app.services.production_term_sheets import sheet_structure
        return number(sheet_structure(sheet).get("payment_basis_amount"))
    return number(sheet.approved_amount)


def _term_date(ref, sheet):
    if not sheet:
        return None
    if ref[0] == CLIENT:
        stored = (sheet.deal_budget_calculation or {}).get("loan_dates") or {}
        return as_date(stored.get("expected_funding_date")) if stored.get("dates_recorded") is not False else None
    return as_date(sheet.expected_funding_date)


def project(profile, ctx=None, *, requested_amount=None, requested_source=None, approved_amount=None,
        recorded_funded_amount=None, identity=None, program_keys=()):
    """Pure display projection. Shared collection projection is not mutated."""
    ctx = ctx or Context()
    profile = profile or SimpleNamespace(id=identity, deal_budget=None, forecast_fee_points=None, forecast_consulting_fee=None,
        financial_plan={}, underwriting_status=None, underwriting_accepted_amount=None)
    ref, active, unresolved = _current_identity(profile, ctx)
    sheet = ctx.sheets.get(ref)
    confirmation, facility = _funding(profile, ctx, ref, active, unresolved)
    plan = getattr(profile, "financial_plan", None) or {}
    requested = ctx.requested_amount if ctx.requested_amount is not None else number(requested_amount)
    request_source = ctx.requested_source if ctx.requested_amount is not None else requested_source or ctx.requested_source
    if request_source == "unavailable" and requested is not None:
        request_source = "current_funding_request"
    choices = [(confirmation.actual_funded_amount if confirmation else None, "actual_funded_amount", "funding_confirmation"),
        (plan.get("new_loan_amount"), "proposal_amount", "working_plan"),
        (_term_amount(ref, sheet) if active and not unresolved else None, "proposal_amount", "client_terms" if ref and ref[0] == CLIENT else "production_terms"),
        (approved_amount if approved_amount is not None else getattr(profile, "underwriting_approved_amount", None), "approved_amount", "approved_amount"),
        (requested, "requested_amount", request_source),
        (getattr(profile, "underwriting_funded_amount", None) if getattr(profile, "underwriting_funded_amount", None) is not None else recorded_funded_amount if recorded_funded_amount is not None else getattr(ctx.dealer, "funded_amount", None), "recorded_funded_amount", "recorded_funded_amount"),
        (getattr(profile, "underwriting_accepted_amount", None), "accepted_amount", "accepted_amount")]
    amount, basis, source = next(((number(value), basis, source) for value, basis, source in choices if number(value) is not None), (None, "unavailable", "unavailable"))
    owner = SimpleNamespace(**{name: getattr(profile, name, None) for name in ("id", "deal_budget", "forecast_fee_points", "forecast_consulting_fee", "financial_plan", "underwriting_term_sheet_amount")})
    owner.deal_budget = deepcopy(owner.deal_budget)
    # Pricing policy is independent of whether recorded terms are adopted into
    # the working proposal. Match the existing narrow fee default contract,
    # without borrowing that sheet's principal or dates into a manual plan.
    policy_client = next((row for key, row in ctx.sheets.items() if key[0] == CLIENT and row.is_current), None)
    keys = ctx.program_keys or list(program_keys) or ([policy_client.program_key] if policy_client else [])
    rate, key = default_origination(keys)
    private = "private_funding" in keys or policy_client is not None and policy_client.funder_type in {"private_fund", "private_capital", "family_office"}
    if private:
        rate, key = Decimal("6.5"), "private_funding"
    configured = [ctx.policies[name] for name in keys if name in ctx.policies]
    defaults = {number(row.qc_fee_default_percent) for row in configured if row.qc_fee_default_percent is not None}
    if len(defaults) == 1 and (not private or set(keys).issubset({"private_funding"})):
        rate, key = defaults.pop(), keys[0] if len(keys) == 1 else None
    caps = [number(row.qc_fee_cap_percent) for row in configured if row.qc_fee_cap_percent is not None]
    if caps:
        rate, key = min(rate, min(caps)), keys[0] if len(keys) == 1 else key
    seeded = seed_default_origination(owner, default_percent=rate, default_program_key=key) if not owner.deal_budget and owner.forecast_fee_points is None else False
    if seeded:
        owner.deal_budget["revision"] = 0
    owner.underwriting_accepted_amount = amount
    value = projection(owner, allow_proposal=False)
    value.update(amount_basis=basis, basis_amount=money(amount), amount_source=source,
        financing_ref=_reference_dto(ref, facility), pricing_loan_amount=money(pricing_loan_amount(profile)))
    if seeded:
        value["source"] = "legacy"
        value["origination_pricing"]["row_id"] = None
    # A zero rate needs no principal, and a disabled/absent configured charge
    # is zero. These are display semantics only; collection authority is intact.
    totals = {"origination": [], "consulting": []}
    for row in value["rows"]:
        if row["amount"] is None and row["applies"] is True and row["method"] == "percent" and row["value"] == 0:
            row["amount"] = 0.0
        totals[row["category"]].append(number(row["amount"]))
    values = [item for group in totals.values() for item in group]
    value["complete"] = all(item is not None for item in values)
    for category, items in totals.items():
        value[category + "_amount"] = money(sum(items, Decimal(0))) if all(item is not None for item in items) else None
    value["total_amount"] = money(sum(values, Decimal(0))) if value["complete"] else None
    value["known_subtotal"] = money(sum((item for item in values if item is not None), Decimal(0)))
    milestone = _closing(profile, ctx, ref, sheet, confirmation, facility, active, unresolved)
    return {"projected_fee_economics": ProjectedFeeEconomics.model_validate(value).model_dump(mode="json"),
        "closing_milestone": milestone.model_dump(mode="json")}


def _closing(profile, ctx, ref, sheet, confirmation, facility, active, unresolved):
    reference = _reference_dto(ref, facility) or {}
    def result(day, source, label, *, actual=False, status="planned", action="edit_plan"):
        return ClosingMilestone(date=day, source=source, label=label, is_actual=actual, status=status, edit_action=action, **reference)
    if confirmation:
        return result(confirmation.actual_funding_date, "actual_funding", "Funded", actual=True, status="funded", action="view_servicing" if facility else "none")
    if facility and not active and not unresolved and facility.status == "closed" and facility.closed_at and facility.closing_date and not facility.funding_confirmation_id:
        return result(facility.closing_date, "closed_facility", "Recorded closing", actual=True, status="closed", action="view_servicing")
    if facility and not unresolved and sheet and _current(ref[0], sheet) and facility.status == "scheduled" and facility.closing_date:
        return result(facility.closing_date, "scheduled_closing", "Scheduled closing", status="scheduled", action="manage_closing")
    plan = getattr(profile, "financial_plan", None) or {}
    expected = as_date(plan.get("new_loan_expected_funding_date"))
    if expected:
        return result(expected, "working_plan", "Planned funding")
    expected = _term_date(ref, sheet) if active and not unresolved else None
    if expected:
        return result(expected, "client_terms" if ref[0] == CLIENT else "production_terms", "Estimated funding", action="edit_terms")
    # Reopening a file must not relabel its former funded/scheduled date as
    # the new proposal's closing merely because a profile mirror remains.
    old_dates = {row.closing_date for row in ctx.facilities}
    loan_date = as_date(getattr(ctx.loan, "close_date", None))
    if loan_date and loan_date not in old_dates and not active and not unresolved:
        return result(loan_date, "loan_close_date", "Loan target closing", action="edit_loan")
    staff = as_date(getattr(profile, "estimated_close_date", None))
    if staff and staff not in old_dates:
        return result(staff, "staff_estimate", "Estimated closing", action="edit_estimate")
    return ClosingMilestone(**reference)


async def for_profile(db, profile, **kwargs):
    contexts = await bulk_contexts(db, [profile])
    return project(profile, contexts[profile.id], **kwargs)


async def intake_owners(db, intakes):
    """Exact profile ownership without loading term/funding projection context."""
    from app.models.application_profile import ApplicationProfile
    ids = [row.id for row in intakes]
    if not ids:
        return {}
    profiles = (await db.execute(select(ApplicationProfile, DealerBusiness.handoff_intake_id)
        .outerjoin(DealerBusiness, DealerBusiness.id == ApplicationProfile.dealer_id)
        .where(or_(ApplicationProfile.intake_id.in_(ids), DealerBusiness.handoff_intake_id.in_(ids))))).all()
    owners = {}
    for profile, handoff_id in profiles:
        intake_id = profile.intake_id or handoff_id
        if intake_id in ids and (profile.intake_id or intake_id not in owners):
            owners[intake_id] = profile
    return owners


async def intake_contexts(db, intakes):
    """Load exact intake ownership and current financial context in fixed batches."""
    from app.services.funding_requests import requested_programs
    owners = await intake_owners(db, intakes)
    contexts = await bulk_contexts(db, owners.values())
    requested_keys = {item.get("program_key") or item.get("key") for intake in intakes for item in requested_programs(intake)} - {None}
    page_policies = await _policies(db, requested_keys)
    return owners, contexts, page_policies


async def for_intakes(db, intakes):
    """Decorate only the actual authorized page, with no profile creation."""
    from app.services.funding_requests import requested_programs
    owners, contexts, page_policies = await intake_contexts(db, intakes)
    output = {}
    for intake in intakes:
        profile = owners.get(intake.id)
        keys = [item.get("program_key") or item.get("key") for item in requested_programs(intake)]
        output[intake.id] = {"profile_id": profile.id if profile else None, **project(profile,
            contexts[profile.id] if profile else Context(program_keys=keys, policies=page_policies), identity=intake.id, program_keys=keys,
            requested_amount=intake_requested_amount(intake), requested_source="intake_request")}
    return output
