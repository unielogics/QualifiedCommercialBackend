"""Working fee defaults; these never amend issued financing or payment records."""
from copy import deepcopy
from datetime import UTC, datetime
from decimal import Decimal
from types import SimpleNamespace

from sqlalchemy import select

from app.models.application_profile import ApplicationProgramSelection
from app.models.application_terms import ApplicationTermSheet
from app.models.funding_program import FundingProgramCatalog, FundingProgramCommercialTerms

DEFAULT_ORIGINATION_PERCENT = Decimal("4")
PRIVATE_ORIGINATION_PERCENT = Decimal("6.5")
# Exact catalog identities only. A loan's duration/category does not identify a program.
PRIVATE_PROGRAM_KEYS = frozenset({"private_funding"})
PRIVATE_FUNDER_TYPES = frozenset({"private_fund", "private_capital", "family_office"})
DEFAULT_SOURCE_PREFIX = "qc_fee_default:v1:"


def default_origination(program_keys=()):
    private = sorted(set(program_keys) & PRIVATE_PROGRAM_KEYS)
    return (PRIVATE_ORIGINATION_PERCENT, private[0]) if private else (DEFAULT_ORIGINATION_PERCENT, None)


def is_automatic_default(row):
    return row.get("origin") == "program_default" and str(row.get("source_ref") or "").startswith(DEFAULT_SOURCE_PREFIX)


def seed_default_origination(profile, program_keys=(), *, include_existing=False, actor_user_id=None,
        default_percent=None, default_program_key=None):
    """Seed a new file or update our own untouched default after program selection.

    Existing manual/legacy rows, zeros, disabled rows and an explicitly saved empty
    budget are authoritative. Only this versioned provenance permits automatic changes.
    """
    from app.services.deal_budget import legacy_row, number, project_legacy, snapshot

    raw = getattr(profile, "deal_budget", None)
    before = snapshot(profile)
    rows = before.get("rows") or []
    current = [row for row in rows if row.get("category") == "origination" and row.get("payer", "borrower") == "borrower"
        and (row.get("recipient_role") or "platform") == "platform" and row.get("timing", "closing") == "closing"]
    if len(current) > 1 or current and not is_automatic_default(current[0]):
        return False
    if current and (not current[0].get("enabled", True) or current[0].get("method") != "percent"
            or current[0].get("applicability", "all") != "all" or current[0].get("basis", "loan_amount") != "loan_amount"
            or (number(current[0].get("value")) or Decimal(0)) <= 0):
        return False
    if not current and (bool(raw) and not include_existing or getattr(profile, "forecast_fee_points", None) is not None):
        return False
    amount, key = default_origination(program_keys)
    if default_percent is not None:
        amount, key = Decimal(str(default_percent)), default_program_key
    replacement = legacy_row(profile, "forecast_fee_points", amount)
    replacement.update(origin="program_default", source_ref=DEFAULT_SOURCE_PREFIX + (key or "general"))
    if current:
        replacement["id"] = current[0]["id"]
        if current[0] == replacement:
            return False
    after = deepcopy(before)
    after["rows"] = [replacement if current and row["id"] == current[0]["id"] else row for row in rows]
    if not current:
        after["rows"].append(replacement)
    after["revision"] = before.get("revision", 0) + 1
    after["costs_confirmed"] = False
    after["updated_at"] = datetime.now(UTC).isoformat()
    after["updated_by_user_id"] = str(actor_user_id) if actor_user_id else None
    profile.deal_budget = after
    project_legacy(profile, after)
    return True


async def selected_program_keys(db, profile_id):
    return list((await db.execute(select(ApplicationProgramSelection.program_key).where(
        ApplicationProgramSelection.profile_id == profile_id,
        ApplicationProgramSelection.removed_at.is_(None),
    ))).scalars().all())


async def current_term_context(db, profile_id):
    return (await db.execute(select(ApplicationTermSheet.program_key, ApplicationTermSheet.funder_type).where(
        ApplicationTermSheet.profile_id == profile_id, ApplicationTermSheet.is_current.is_(True),
    ))).one_or_none()


async def default_context(db, profile, *, program_keys=None):
    selected = await selected_program_keys(db, profile.id) if program_keys is None else list(program_keys)
    term = await current_term_context(db, profile.id)
    keys = selected or ([term.program_key] if term else [])
    private = bool(set(keys) & PRIVATE_PROGRAM_KEYS or term and term.funder_type in PRIVATE_FUNDER_TYPES)
    rate = PRIVATE_ORIGINATION_PERCENT if private else DEFAULT_ORIGINATION_PERCENT
    key = "private_funding" if private else None
    if keys:
        terms = (await db.execute(select(FundingProgramCommercialTerms.qc_fee_cap_percent,
            FundingProgramCommercialTerms.qc_fee_default_percent).join(FundingProgramCatalog,
                FundingProgramCatalog.id == FundingProgramCommercialTerms.program_id).where(
                    FundingProgramCatalog.program_key.in_(keys), FundingProgramCommercialTerms.status == "published",
        ))).all()
        defaults = {Decimal(str(item.qc_fee_default_percent)) for item in terms if item.qc_fee_default_percent is not None}
        # A private funding source retains its private default unless the staff
        # explicitly chose a priced program. Its old broad category is not a fee policy.
        if len(defaults) == 1 and (not private or set(keys).issubset(PRIVATE_PROGRAM_KEYS)):
            rate = defaults.pop()
            key = keys[0] if len(keys) == 1 else None
        caps = [Decimal(str(item.qc_fee_cap_percent)) for item in terms if item.qc_fee_cap_percent is not None]
        if caps:
            rate = min(rate, min(caps))
            key = keys[0] if len(keys) == 1 else key
    return rate, key


async def read(db, profile):
    from app.schemas.fee_economics import FeePricingRead
    from app.services.fee_economics import projection
    from app.services.funding_programs import published_qc_fee_cap_for_profile
    from app.services.use_of_funds import source_funding_data

    rate, key = await default_context(db, profile)
    requested, *_ = await source_funding_data(db, profile)
    from app.services.file_economics_projection import for_profile
    display = await for_profile(db, profile)
    return FeePricingRead(fee_economics=projection(profile, requested_amount=requested), default_origination_percent=rate,
        default_program_key=key, qc_fee_cap_percent=await published_qc_fee_cap_for_profile(db, profile), **display)


def unmaterialized_projection(identity, requested_amount, *, program_keys=()):
    """A labelled working estimate for an authorized file row, without a DB write."""
    from app.services.deal_budget import snapshot
    from app.services.fee_economics import projection

    owner = SimpleNamespace(id=identity, deal_budget=None, forecast_fee_points=None,
        forecast_consulting_fee=None, underwriting_accepted_amount=None, financial_plan={})
    seed_default_origination(owner, program_keys)
    owner.deal_budget = snapshot(owner)
    owner.deal_budget["revision"] = 0
    result = projection(owner, requested_amount=requested_amount)
    result["source"] = "legacy"
    # There is no persisted row/revision to target until the editor resolves the file.
    result["origination_pricing"]["row_id"] = None
    return result
