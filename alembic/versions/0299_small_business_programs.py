"""Publish the authorized Small Business Loans schedule and its staff review checklists."""

from __future__ import annotations

import json
from uuid import NAMESPACE_URL, uuid5

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert

from alembic import op

revision = "0299_small_business_programs"
down_revision = "0298_filed_ach_agreements"
branch_labels = None
depends_on = None

SOURCE = "Authorized Commercial Financing Programs, section 2"
DISCLOSURE = "Subject to current credit, collateral, pricing, eligibility, underwriting and capital requirements."
PROGRAMS = (
    ("small_business_ez_term", "EZ Term Loan", 50_000, 500_000, 36, 60,
     "Working capital and eligible commercial debt refinancing.",
     "Document how much is for operations and how much is for refinancing. For a refinance, identify the obligations and confirm current payoff amounts."),
    ("small_business_fast_working_capital", "Fast Working Capital Loan", 50_000, 250_000, 24, 24,
     "Business operations and liquidity requirements.",
     "Confirm the operating expense or liquidity need, when funds are needed, and how the requested amount was calculated."),
    ("small_business_secured_mca_refinancing", "Secured MCA Refinancing", None, 3_000_000, 24, 60,
     "Secured refinancing and consolidation of eligible MCA obligations.",
     "Review existing advances, payoff statements and proposed collateral. Confirm which obligations may be refinanced before quoting a structure."),
    ("small_business_jumbo_term", "Jumbo Term Loan", 150_000, 15_000_000, 24, 24,
     "Large-balance commercial financing.",
     "Document the planned uses, their amounts and timing, and the business cash flow available to service the requested facility."),
)


def _id(key: str, record: str) -> str:
    return uuid5(NAMESPACE_URL, f"https://qualifiedcommercial.com/catalog/{key}/v1/{record}").hex


def _seed(table_name: str, row: dict) -> None:
    # Inline frozen catalog data so both online and --sql migrations use the
    # destination column's native UUID/JSONB input conversion.
    table = sa.table(table_name, *(sa.column(name) for name in row))
    values = {}
    for name, value in row.items():
        if isinstance(value, (dict, list)):
            value = json.dumps(value)
        values[name] = value if isinstance(value, sa.sql.ClauseElement) else op.inline_literal(value)
    statement = insert(table).values(values)
    if table_name == "funding_program_catalog":
        # A rollback suppresses a seeded identity without deleting a pinned
        # application. An ordinary staff retirement has an actual timestamp.
        statement = statement.on_conflict_do_update(
            index_elements=[table.c.id], set_={"status": op.inline_literal("active")},
            where=sa.and_(table.c.status == op.inline_literal("retired"), table.c.retired_at.is_(None),
                          table.c.retired_by_user_id.is_(None)),
        )
    else:
        statement = statement.on_conflict_do_nothing(index_elements=[table.c.id])
    op.execute(statement)


def upgrade() -> None:
    for order, (key, name, low, high, min_months, max_months, purpose, purpose_check) in enumerate(PROGRAMS, 1):
        program_id = _id(key, "catalog")
        playbook_id = _id(key, "criteria")
        _seed("funding_program_catalog", {
            "id": program_id, "program_key": key, "public_slug": key.replace("_", "-"),
            "name": name, "short_description": f"Small Business Loans. {purpose}",
            "display_order": order, "status": "active", "retired_at": None, "retired_by_user_id": None,
        })
        _seed("funding_program_scopes", {
            "id": _id(key, "scope"), "program_id": program_id,
            "vertical": "main_street", "scope_key": "small_business_loans", "is_active": True,
        })
        _seed("funding_program_commercial_terms", {
            "id": _id(key, "terms"), "program_id": program_id, "version": 1, "status": "published",
            "minimum_amount": low, "maximum_amount": high,
            "minimum_term_months": min_months, "maximum_term_months": max_months,
            "pricing_basis": "file_specific", "disclosures": [DISCLOSURE],
            "source_reference": SOURCE, "published_at": sa.func.current_timestamp(),
        })
        bounds = [{"field": "requested_amount", "op": "lte", "value": high}]
        if low is not None:
            bounds.insert(0, {"field": "requested_amount", "op": "gte", "value": low})
        _seed("ai_playbook_templates", {
            "id": playbook_id, "funding_program_id": program_id, "product_key": key,
            "owner_type": "platform", "playbook_type": "loan_product", "name": name,
            "description": f"Staff review for the authorized Small Business Loans schedule. {purpose}",
            "version": 1, "status": "published", "is_active": True, "published_at": sa.func.current_timestamp(),
            "rules": {"fit": {"all": bounds}, "review_mode": "staff_review", "source_reference": SOURCE},
        })
        for position, (item, label, instructions) in enumerate((
            ("intended_use", "Verify the use of proceeds", purpose_check),
            ("underwriting_review", "Review underwriting and funding availability",
             "Review current credit, collateral, cash flow, eligibility, pricing and available capital. Record the underwriting disposition and the basis for it on this file."),
        ), 1):
            _seed("ai_collection_requirements", {
                "id": _id(key, item), "playbook_id": playbook_id, "requirement_key": item,
                "requirement_kind": "human_review", "label": label, "category": "financials",
                "required_level": "required", "blocks_stage": "underwriting", "visibility": ["underwriter"],
                "default_owner_type": "funding_locked", "verification_required": True,
                "can_agent_override": False, "can_underwriter_waive": False,
                "completion_mode": "requires_human_verify", "display_order": position * 10,
                "objective_text": label, "completion_criteria": instructions,
            })


def downgrade() -> None:
    catalog = sa.table("funding_program_catalog", sa.column("id"), sa.column("status"))
    seeded_ids = [op.inline_literal(_id(row[0], "catalog")) for row in PROGRAMS]
    op.execute(catalog.update().where(catalog.c.id.in_(seeded_ids), catalog.c.status == op.inline_literal("active"))
               .values(status=op.inline_literal("retired")))
