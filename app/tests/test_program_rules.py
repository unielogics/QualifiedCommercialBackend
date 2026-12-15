from __future__ import annotations

import asyncio
import importlib.util
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch
from uuid import uuid4

import pytest
from pydantic import ValidationError

from app.enums import LoanStage
from app.schemas.application_profile import ProgramFitCandidate
from app.schemas.funding_program import (
    FundingProgramScopePatch,
    FundingProgramScopeWrite,
    FundingProgramVersionCreate,
)
from app.services import application_programs, funding_programs
from app.services.application_programs import (
    AI_EVIDENCE_DECISION_ALGORITHM,
    _accepted_entity_aliases,
    _analysis_nsf_count,
    _automatic_candidate,
    _automatic_evidence_decision,
    _corroborated_entity_aliases,
    _coverage_for_files,
    _entities_match,
    _evidence_decision_context_key,
    _evidence_decision_transition_key,
    _is_lending_applicable,
    _requirement_is_effectively_accepted,
    _requirement_needs_client_evidence,
    _requires_human_verification,
    _scope_match,
    analysis_is_high_confidence_match,
)
from app.services.intake_chat_actions import _idempotency_key as chat_action_idempotency_key
from app.services.missing_item_automation import _idempotency_key as missing_email_idempotency_key
from app.services.program_rules import ProgramRuleError, evaluate_rules, validate_rules


def test_program_rules_evaluate_bounded_deterministic_criteria() -> None:
    rules = {
        "fit": {
            "all": [
                {"field": "annual_revenue", "op": "gte", "value": 500_000},
                {"field": "industry", "op": "in", "value": ["dealer", "retail"]},
                {
                    "field": "business_bank_statements_6_months",
                    "op": "evidence_available",
                },
            ]
        }
    }

    result = evaluate_rules(
        rules,
        {
            "annual_revenue": 750_000,
            "industry": "dealer",
            "evidence_available": {"business_bank_statements_6_months"},
        },
    )

    assert result.matched is True
    assert result.passed == 3
    assert result.total == 3
    assert result.confidence == 1.0


@pytest.mark.parametrize(
    "rules",
    [
        {"fit": {"field": "revenue", "op": "python", "value": "__import__('os')"}},
        {"fit": {"field": "revenue", "op": "gte", "value": "lots"}},
        {"fit": {"all": []}},
        {"fit": {"field": "revenue", "op": "eq", "value": 1, "script": "return true"}},
    ],
)
def test_program_rules_reject_executable_or_unbounded_shapes(rules: dict) -> None:
    with pytest.raises(ProgramRuleError):
        validate_rules(rules)


def test_catalog_authoring_rejects_unknown_fields_but_legacy_evaluation_remains_readable() -> None:
    legacy = {"fit": {"field": "facts.annual_revenue", "op": "gte", "value": 500_000}}

    result = evaluate_rules(legacy, {"facts": {"annual_revenue": 750_000}})

    assert result.matched is True
    with pytest.raises(ProgramRuleError, match="Unsupported program fit field"):
        validate_rules(legacy, enforce_supported_fields=True)
    with pytest.raises(ProgramRuleError, match="bounded integer"):
        validate_rules(
            {"priority": "first", "fit": {"field": "revenue", "op": "gte", "value": 1}},
            enforce_supported_fields=True,
        )


def test_scope_authoring_expands_bounded_naics_ranges_and_rejects_free_text() -> None:
    scope = FundingProgramScopeWrite(
        vertical="main_street",
        naics_prefixes=["31-33", "33", " 445 "],
    )

    assert scope.naics_prefixes == ["31", "32", "33", "445"]
    with pytest.raises(ValidationError):
        FundingProgramScopeWrite(vertical="main_street", naics_prefixes=["manufacturing"])


@pytest.mark.asyncio
async def test_catalog_patch_can_explicitly_clear_short_description() -> None:
    payload = FundingProgramScopePatch(
        short_description=None,
        reason="Remove the outdated public description",
        confirmed=True,
    )
    program = SimpleNamespace(
        id=uuid4(),
        program_key="working_capital",
        name="Working capital",
        short_description="Outdated",
        display_order=10,
        new_loan_ucc=True,
    )
    db = SimpleNamespace(add=Mock())

    await funding_programs.update_program(
        db,
        program,
        payload,
        SimpleNamespace(id=uuid4()),
    )

    assert program.short_description is None


def test_version_read_round_trips_every_requirement_instruction() -> None:
    playbook = SimpleNamespace(
        id=uuid4(),
        version=4,
        status="published",
        rules={"fit": {"field": "revenue", "op": "gte", "value": 1}},
        published_at=datetime.now(UTC),
    )
    requirement = SimpleNamespace(
        requirement_key="debt_schedule",
        label="Debt schedule",
        category="financials",
        required_level="required",
        applies_when={"field": "revenue", "op": "gte", "value": 1},
        blocks_stage="underwriting",
        visibility=["borrower", "underwriter"],
        can_underwriter_waive=False,
        verification_required=True,
        expiration_days=90,
        ai_request_message_template="Please upload the current debt schedule.",
        completion_mode="requires_human_verify",
        display_order=7,
        objective_text="Collect all current business obligations.",
        completion_criteria="Every open debt has lender, balance, and payment.",
    )

    result = funding_programs._version_read(playbook, [requirement])
    row = result.requirements[0]

    assert row.applies_when == requirement.applies_when
    assert row.blocks_stage == "underwriting"
    assert row.can_underwriter_waive is False
    assert row.expiration_days == 90
    assert row.ai_request_message_template == requirement.ai_request_message_template
    assert row.objective_text == requirement.objective_text
    assert row.completion_criteria == requirement.completion_criteria


def test_authoritative_published_version_uses_highest_approved_version() -> None:
    program_id = uuid4()

    def row(version: int, *, owner_type: str = "platform", status: str = "published"):
        return SimpleNamespace(
            id=uuid4(),
            funding_program_id=program_id,
            playbook_type="loan_product",
            status=status,
            is_active=True,
            owner_type=owner_type,
            version=version,
            published_at=datetime(2026, 1, version, tzinfo=UTC),
            created_at=datetime(2026, 1, version, tzinfo=UTC),
        )

    older_funding_owned = row(2, owner_type="funding")
    newest = row(3)
    draft = row(9, status="draft")

    selected = funding_programs.authoritative_published_versions(
        [older_funding_owned, draft, newest]
    )

    assert selected[program_id] is newest


def test_program_version_rejects_invalid_requirement_taxonomy() -> None:
    with pytest.raises(ValidationError):
        FundingProgramVersionCreate(
            rules={"fit": {"field": "annual_revenue", "op": "gte", "value": 1}},
            requirements=[
                {
                    "requirement_key": "Tax Returns",
                    "label": "Tax returns",
                    "category": "made_up_category",
                }
            ],
            reason="Reviewed invalid payload",
            confirmed=True,
        )


def test_missing_published_fit_rule_is_not_an_implicit_match() -> None:
    result = evaluate_rules({}, {"annual_revenue": 1_000_000})

    assert result.matched is False
    assert result.total == 0
    assert result.reasons == ["No published fit rule"]


def _candidate(key: str, *, eligible: bool, confidence: float = 0) -> ProgramFitCandidate:
    return ProgramFitCandidate(
        program_key=key,
        program_name=key.replace("_", " ").title(),
        catalog_id=uuid4(),
        public_slug=key.replace("_", "-"),
        playbook_id=uuid4(),
        playbook_version=1,
        eligible=eligible,
        recommendation_status="recommended" if eligible else "not_eligible",
        fit_score=confidence * 100,
        confidence=confidence,
        priority=0,
        reasons=[],
    )


def test_automatic_program_selects_only_an_eligible_real_product() -> None:
    profile = SimpleNamespace(vertical="dealer")
    baseline = _candidate("business_baseline", eligible=False)
    fit = _candidate("equipment_financing", eligible=True, confidence=0.8)

    assert _automatic_candidate(profile, [fit, baseline]) is fit
    assert _automatic_candidate(profile, [baseline]) is None
    assert _automatic_candidate(SimpleNamespace(vertical="mca"), [baseline]) is None


@pytest.mark.parametrize("intent_kind", ["non_lending", "route_out"])
def test_non_lending_intents_do_not_apply_program_readiness(intent_kind: str) -> None:
    assert _is_lending_applicable({"intent_kind": intent_kind}) is False


def test_lending_intent_applies_program_readiness() -> None:
    assert _is_lending_applicable({"intent_kind": "lending"}) is True


def test_requirement_advances_only_after_effective_acceptance() -> None:
    partial = SimpleNamespace(
        status="received_unverified",
        evidence_file_id=uuid4(),
        provenance={"coverage": {"required": 6, "current": 5, "complete": False}},
    )
    complete = SimpleNamespace(
        status="received_unverified",
        evidence_file_id=uuid4(),
        provenance={"coverage": {"required": 6, "current": 6, "complete": True}},
    )

    assert _requirement_is_effectively_accepted(partial, None) is False
    assert _requirement_is_effectively_accepted(complete, None) is False
    complete.status = "verified"
    assert _requirement_is_effectively_accepted(complete, None) is True
    assert _requirement_needs_client_evidence(partial) is True
    assert _requirement_needs_client_evidence(complete) is False


def test_staff_verify_completion_mode_prevents_automatic_verification() -> None:
    assert _requires_human_verification(
        SimpleNamespace(
            verification_required=False,
            completion_mode="requires_human_verify",
        )
    ) is True
    assert _requires_human_verification(
        SimpleNamespace(
            verification_required=False,
            completion_mode="ai_can_complete",
        )
    ) is False


def test_catalog_contains_exact_products_and_vertical_placements() -> None:
    migration_path = Path("alembic/versions/0211_program_catalog_ai_evidence.py")
    spec = importlib.util.spec_from_file_location("migration_0211", migration_path)
    assert spec and spec.loader
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)

    keys = [row[0] for row in migration.PROGRAMS]
    assert len(keys) == 22
    assert len(set(keys)) == 22
    assert "business_baseline" not in keys
    ids = {key: uuid4() for key in keys}
    scopes = migration._catalog_scopes(ids)
    counts = {
        vertical: len({row["program_id"] for row in scopes if row["vertical"] == vertical})
        for vertical in ("real_estate", "dealer", "main_street", "mca")
    }
    assert counts == {"real_estate": 8, "dealer": 8, "main_street": 12, "mca": 1}


def test_legacy_fit_imports_are_bounded_inactive_drafts() -> None:
    migration_path = Path("alembic/versions/0212_legacy_fit_rule_drafts.py")
    spec = importlib.util.spec_from_file_location("migration_0212", migration_path)
    assert spec and spec.loader
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)

    assert "business_baseline" not in migration.LEGACY_FIT_RULE_DRAFTS
    assert set(migration.LEGACY_FIT_RULE_DRAFTS) == {
        "sba_7a",
        "dealer_real_estate_capital",
        "ez_term",
        "microcap",
        "line_of_credit",
        "equipment_financing",
        "jumbo_term",
        "hybrid_term_loc",
        "transportation_finance",
        "sba_grocery",
        "sba_made_in_america",
    }
    for rules in migration.LEGACY_FIT_RULE_DRAFTS.values():
        validate_rules(rules)
        assert rules["import"]["review_required"] is True
        assert rules["import"]["status"] == "provisional"

    assert migration.LEGACY_FIT_RULE_DRAFTS["microcap"]["unresolved_review_items"]
    assert migration.LEGACY_FIT_RULE_DRAFTS["sba_7a"]["unresolved_review_items"]


def test_nsf_count_prefers_explicit_month_rows() -> None:
    analysis = SimpleNamespace(
        analysis={
            "key_facts": {
                "nsf_or_overdraft_count": 99,
                "months": [
                    {"month": "2026-01", "nsf_or_overdraft_count": 1},
                    {"month": "2026-02", "nsf_count": 2},
                ],
            }
        }
    )

    assert _analysis_nsf_count(analysis) == 3


def test_hard_scope_requires_industry_or_declared_facts() -> None:
    transportation = SimpleNamespace(
        intake_variants=[],
        intent_keys=[],
        industry_keys=["trucking_logistics"],
        naics_prefixes=["48", "49"],
        required_fact_keys=[],
    )
    dealer_collateral = SimpleNamespace(
        intake_variants=[],
        intent_keys=[],
        industry_keys=[],
        naics_prefixes=[],
        required_fact_keys=["declared_collateral"],
    )

    assert (
        _scope_match(transportation, {"industry_key": "retail", "naics_code": "445110"})[0] is False
    )
    assert _scope_match(transportation, {"industry_key": "", "naics_code": "484121"})[0] is True
    assert (
        _scope_match(
            SimpleNamespace(
                intake_variants=[],
                intent_keys=[],
                industry_keys=[],
                naics_prefixes=["31-33"],
                required_fact_keys=[],
            ),
            {"industry_key": "automotive", "naics_code": "32 - Manufacturing"},
        )[0]
        is True
    )
    assert (
        _scope_match(
            SimpleNamespace(
                intake_variants=[],
                intent_keys=[],
                industry_keys=[],
                naics_prefixes=["44", "45"],
                required_fact_keys=[],
            ),
            {"industry_key": "retail", "naics_code": None},
        )[0]
        is None
    )
    assert (
        _scope_match(
            SimpleNamespace(
                intake_variants=[],
                intent_keys=[],
                industry_keys=[],
                naics_prefixes=["invalid legacy value"],
                required_fact_keys=[],
            ),
            {"industry_key": "retail", "naics_code": "441110"},
        )[0]
        is None
    )
    assert (
        _scope_match(
            SimpleNamespace(
                intake_variants=[],
                intent_keys=[],
                industry_keys=[],
                naics_prefixes=["44"],
                required_fact_keys=[],
            ),
            {"industry_key": "retail", "naics_code": "44-45"},
        )[0]
        is None
    )
    assert _scope_match(dealer_collateral, {"declared_collateral": False})[0] is False
    assert _scope_match(dealer_collateral, {"declared_collateral": None})[0] is None


def test_ai_decisions_validate_type_period_duplicates_and_warn_on_entity() -> None:
    requirement = SimpleNamespace(
        requirement_key="business_bank_statements_6_months",
        label="Last 6 months business bank statements",
        category="financials",
    )
    file = SimpleNamespace(
        file_name="Bank statement 2026-08.pdf",
        content_hash="same-hash",
        statement_period="2026-08",
    )
    analysis = SimpleNamespace(
        status="completed",
        content_hash="same-hash",
        confidence="high",
        classification="bank_statement",
        error=None,
        skip_reason=None,
        skip_detail=None,
        analysis={"profile_facts": {"legal_entity_name": {"value": "Good Warranty Solutions LLC"}}},
    )

    accepted = _automatic_evidence_decision(
        requirement=requirement,
        file=file,
        analysis=analysis,
        expected_entity="Good Warranty Solutions",
        duplicate_content=False,
    )
    wrong_entity = _automatic_evidence_decision(
        requirement=requirement,
        file=file,
        analysis=analysis,
        expected_entity="Another Company",
        duplicate_content=False,
    )
    duplicate = _automatic_evidence_decision(
        requirement=requirement,
        file=file,
        analysis=analysis,
        expected_entity="Good Warranty Solutions",
        duplicate_content=True,
    )
    entity_unconfirmed = _automatic_evidence_decision(
        requirement=requirement,
        file=file,
        analysis=SimpleNamespace(
            **{
                **analysis.__dict__,
                "analysis": {"profile_facts": {}},
            }
        ),
        expected_entity="Good Warranty Solutions",
        duplicate_content=False,
    )

    assert accepted[:2] == ("accepted", "validated")
    assert wrong_entity[:2] == ("accepted", "entity_mismatch_warning")
    assert "staff should confirm" in wrong_entity[2]
    assert "Do not combine" in wrong_entity[2]
    assert duplicate[:2] == ("needs_more", "duplicate")
    assert entity_unconfirmed[:2] == ("accepted", "entity_unconfirmed_warning")


def test_password_protected_skip_retains_actionable_reason_code() -> None:
    decision = _automatic_evidence_decision(
        requirement=SimpleNamespace(
            requirement_key="business_bank_statements_6_months",
            label="Last 6 months business bank statements",
            category="financials",
        ),
        file=SimpleNamespace(
            file_name="locked.pdf",
            content_hash="locked-hash",
            statement_period=None,
        ),
        analysis=SimpleNamespace(
            status="skipped",
            content_hash="locked-hash",
            confidence=None,
            classification="unreadable",
            error=None,
            skip_reason="password_protected",
            skip_detail="This PDF requires a password.",
        ),
        expected_entity="Sample Auto Sales",
        duplicate_content=False,
    )

    assert decision[:2] == ("needs_more", "password_protected")


@pytest.mark.parametrize(
    ("expected", "observed"),
    [
        ("Good Warranty Solutions", "Good Warranty Solutions LLC"),
    ],
)
def test_entity_matching_accepts_legal_suffix_normalization(expected: str, observed: str) -> None:
    assert _entities_match(expected, observed) is True


@pytest.mark.parametrize(
    ("expected", "observed"),
    [
        ("Sample Auto Sales", "Sample Auto Repair"),
        ("Sample Auto Sales", "Amazing Sample Auto Sales"),
        ("Sample Auto", "Sample Auto and Service"),
        ("Sample Auto Sales", "Sample Auto Sales East"),
        ("Sample Auto Sales", "Sample Auto Sales and Leasing"),
        ("Sample Auto Sales", "Sample Auto Sales and Service Center"),
        ("Sample Auto Sales", "Sample Auto Sales and Service, Inc."),
        ("Sample Auto Sales and Service, Inc.", "Sample Auto Sales"),
    ],
)
def test_entity_matching_rejects_generic_or_merely_similar_names(expected: str, observed: str) -> None:
    assert _entities_match(expected, observed) is False


def test_ai_decision_accepts_a_legal_name_expansion() -> None:
    requirement = SimpleNamespace(
        requirement_key="business_bank_statements_6_months",
        label="Last 6 months business bank statements",
        category="financials",
    )
    file = SimpleNamespace(
        file_name="Sample Auto statement.pdf",
        content_hash="sample-hash",
        statement_period="2026-08",
    )
    analysis = SimpleNamespace(
        id=uuid4(),
        status="completed",
        content_hash="sample-hash",
        confidence="high",
        classification="bank_statement",
        error=None,
        skip_reason=None,
        skip_detail=None,
        analysis={"profile_facts": {"legal_entity_name": {"value": "Sample Auto Sales and Service, Inc."}}},
    )
    corroborating = SimpleNamespace(
        id=uuid4(),
        status="completed",
        content_hash="tax-hash",
        confidence="high",
        classification="tax_return",
        analysis={"profile_facts": {"legal_entity_name": {"value": "Sample Auto Sales and Service, Inc."}}},
    )
    aliases = _corroborated_entity_aliases(
        "Sample Auto Sales", [analysis, corroborating]
    )

    decision = _automatic_evidence_decision(
        requirement=requirement,
        file=file,
        analysis=analysis,
        expected_entity="Sample Auto Sales",
        duplicate_content=False,
        corroborated_entities=aliases,
    )

    assert decision[:2] == ("accepted", "validated")
    assert aliases == {"sampleautosalesservice"}
    assert AI_EVIDENCE_DECISION_ALGORITHM == "ai-evidence-v5-content-first-review"


@pytest.mark.asyncio
async def test_operator_accepted_legal_name_becomes_an_authoritative_alias() -> None:
    accepted = SimpleNamespace(
        value={"value": "Sample Auto Sales East, Inc."},
        normalized_value="sample auto sales east inc",
    )
    result = SimpleNamespace(
        scalars=lambda: SimpleNamespace(all=lambda: [accepted])
    )
    db = SimpleNamespace(execute=AsyncMock(return_value=result))

    aliases = await _accepted_entity_aliases(db, uuid4())

    assert aliases == {"sampleautosaleseast"}


def test_one_document_type_cannot_self_corroborate_an_entity_alias() -> None:
    analyses = [
        SimpleNamespace(
            id=uuid4(),
            status="completed",
            content_hash=f"hash-{index}",
            confidence="high",
            classification="bank_statement",
            analysis={
                "profile_facts": {
                    "legal_entity_name": {"value": "Sample Auto Sales East, Inc."}
                }
            },
        )
        for index in range(3)
    ]

    assert _corroborated_entity_aliases("Sample Auto Sales", analyses) == set()


def test_evidence_decision_key_appends_alias_corroboration_add_and_remove() -> None:
    common = {
        "link_id": uuid4(),
        "content_hash": "statement-hash",
        "analysis_version": 1,
        "criteria_version": 3,
        "analyzed_at": "2026-09-14T19:05:00+00:00",
        "expected_entity": "Sample Auto Sales",
        "duplicate_content": False,
    }

    before_context = _evidence_decision_context_key(
        **common, corroborated_entities=set()
    )
    corroborated_context = _evidence_decision_context_key(
        **common, corroborated_entities={"sampleautosalesservice"}
    )
    after_removal_context = _evidence_decision_context_key(
        **common, corroborated_entities=set()
    )
    before = _evidence_decision_transition_key(before_context, None)
    corroborated = _evidence_decision_transition_key(
        corroborated_context, "decision-before"
    )
    after_removal = _evidence_decision_transition_key(
        after_removal_context, "decision-corroborated"
    )

    assert corroborated != before
    assert after_removal_context == before_context
    assert after_removal != before

    renamed = _evidence_decision_context_key(
        **{**common, "expected_entity": "Sample Auto Sales and Service"},
        corroborated_entities=set(),
    )
    duplicate = _evidence_decision_context_key(
        **{**common, "duplicate_content": True}, corroborated_entities=set()
    )
    assert renamed != before_context
    assert duplicate != before_context

    conjunction_changed = _evidence_decision_context_key(
        **{**common, "expected_entity": "Sample and Auto Sales"},
        corroborated_entities=set(),
    )
    ampersand_equivalent = _evidence_decision_context_key(
        **{**common, "expected_entity": "Sample & Auto Sales"},
        corroborated_entities=set(),
    )
    assert conjunction_changed != before_context
    assert ampersand_equivalent == conjunction_changed


@pytest.mark.asyncio
async def test_decision_head_follows_supersedes_chain_not_random_uuid_order() -> None:
    link = SimpleNamespace(id=uuid4())
    timestamp = datetime(2026, 9, 14, 20, 0, tzinfo=UTC)
    ai = SimpleNamespace(
        id=uuid4(),
        requirement_evidence_id=link.id,
        supersedes_decision_id=None,
        actor_kind="ai",
        created_at=timestamp,
    )
    staff = SimpleNamespace(
        id=uuid4(),
        requirement_evidence_id=link.id,
        supersedes_decision_id=ai.id,
        actor_kind="staff",
        created_at=timestamp,
    )
    rows = SimpleNamespace(scalars=lambda: SimpleNamespace(all=lambda: [ai, staff]))
    db = SimpleNamespace(execute=AsyncMock(return_value=rows))

    latest = await application_programs._latest_evidence_decisions(db, [link])

    assert latest[link.id] is staff


@pytest.mark.asyncio
async def test_unchanged_staff_override_remains_effective_during_reconciliation() -> None:
    file_id = uuid4()
    staff_user_id = uuid4()
    reviewed_at = datetime(2026, 9, 15, 12, 0, tzinfo=UTC)
    link = SimpleNamespace(
        id=uuid4(),
        file_id=file_id,
        verified_at=reviewed_at,
        verified_by_user_id=staff_user_id,
        reason="Staff confirmed the statement belongs to the applicant.",
    )
    file = SimpleNamespace(id=file_id, content_hash="current-content")
    analysis = SimpleNamespace(content_hash="current-content", analysis_version=3)
    staff = SimpleNamespace(
        id=uuid4(),
        requirement_evidence_id=link.id,
        supersedes_decision_id=None,
        actor_kind="staff",
        created_at=reviewed_at,
        content_hash="current-content",
        analysis_version=3,
        decision="accepted",
        explanation="Staff confirmed the statement belongs to the applicant.",
    )
    rows = SimpleNamespace(scalars=lambda: SimpleNamespace(all=lambda: [staff]))
    db = SimpleNamespace(
        execute=AsyncMock(return_value=rows),
        add=Mock(),
        flush=AsyncMock(),
    )
    requirement = SimpleNamespace(verification_required=False)

    effective = await application_programs._reconcile_evidence_decisions(
        db,
        requirement=requirement,
        links=[link],
        inventory={file_id: file},
        analyses={file_id: analysis},
        expected_entity="Sample Auto Sales",
        corroborated_entities={"sampleautosalesandservice"},
        criteria_version=1,
    )

    assert effective[link.id] is staff
    assert link.verified_at == reviewed_at
    assert link.verified_by_user_id == staff_user_id
    assert link.reason == "Staff confirmed the statement belongs to the applicant."
    db.add.assert_not_called()


def test_staff_decisions_use_append_only_transition_keys() -> None:
    source = __import__("inspect").getsource(
        application_programs.override_evidence_decision
    )

    assert "_evidence_decision_transition_key(" in source
    assert "context_key, current.id if current else None" in source


def test_two_document_types_do_not_corroborate_an_unapproved_branch_suffix() -> None:
    analyses = [
        SimpleNamespace(
            id=uuid4(),
            status="completed",
            content_hash=f"hash-{classification}",
            confidence="high",
            classification=classification,
            analysis={
                "profile_facts": {
                    "legal_entity_name": {"value": "Sample Auto Sales East, Inc."}
                }
            },
        )
        for classification in ("bank_statement", "tax_return")
    ]

    assert _corroborated_entity_aliases("Sample Auto Sales", analyses) == set()


def test_coverage_counts_distinct_periods_not_file_count() -> None:
    bank_requirement = SimpleNamespace(
        requirement_key="business_bank_statements_6_months",
        label="Last 6 months business bank statements",
        category="financials",
    )
    files = [
        SimpleNamespace(
            id=uuid4(), file_name=f"Statement 2026-{month:02d}.pdf", statement_period=None
        )
        for month in (1, 2, 2, 3, 4, 5, 6)
    ]

    analyses = {
        file.id: SimpleNamespace(analysis={"key_facts": {"statement_period": f"2026-{month:02d}"}})
        for file, month in zip(files, (1, 2, 2, 3, 4, 5, 6), strict=True)
    }
    complete, coverage = _coverage_for_files(bank_requirement, files, analyses)

    assert complete is True
    assert coverage["current"] == 6
    assert len(coverage["months"]) == 6


def test_combined_financial_statement_satisfies_both_document_types() -> None:
    requirement = SimpleNamespace(
        requirement_key="ytd_p_and_l_balance_sheet",
        label="Year-to-date P&L and balance sheet",
        category="financials",
    )
    file = SimpleNamespace(
        id=uuid4(),
        file_name="Current financials.pdf",
        statement_period=None,
    )
    analysis = SimpleNamespace(
        status="completed",
        classification="current_p_and_l",
        analysis={
            "baseline_categories_supported": [
                "profit and loss",
                "balance sheet",
            ]
        },
    )

    complete, coverage = _coverage_for_files(requirement, [file], {file.id: analysis})

    assert complete is True
    assert coverage["profit_and_loss"] is True
    assert coverage["balance_sheet"] is True


def test_ai_evidence_acceptance_requires_current_high_confidence_content_match() -> None:
    requirement = SimpleNamespace(
        requirement_key="business_tax_returns_2_years",
        label="Last 2 years business tax returns",
        category="financials",
    )
    file = SimpleNamespace(content_hash="current")
    matching = SimpleNamespace(
        status="completed",
        content_hash="current",
        confidence="high",
        classification="tax_return",
    )

    assert analysis_is_high_confidence_match(requirement, file, matching) is True
    assert (
        analysis_is_high_confidence_match(
            requirement,
            file,
            SimpleNamespace(**{**matching.__dict__, "confidence": "medium"}),
        )
        is False
    )
    assert (
        analysis_is_high_confidence_match(
            requirement,
            file,
            SimpleNamespace(**{**matching.__dict__, "content_hash": "stale"}),
        )
        is False
    )
    assert (
        analysis_is_high_confidence_match(
            requirement,
            file,
            SimpleNamespace(**{**matching.__dict__, "classification": "bank_statement"}),
        )
        is False
    )


def test_loaded_program_automatically_starts_underwriting_and_syncs_early_loan() -> None:
    profile = SimpleNamespace(
        id=uuid4(),
        loan_id=uuid4(),
        dealer_id=None,
        primary_bucket_id=None,
        underwriting_status="collecting_docs",
        underwriting_updated_at=None,
        underwriting_updated_by_user_id=uuid4(),
    )
    loan = SimpleNamespace(id=profile.loan_id, stage=LoanStage.COLLECTING_DOCS)

    class Db:
        async def get(self, model, key):
            return loan if key == loan.id else None

        async def flush(self):
            return None

    with (
        patch.object(application_programs, "log_activity", AsyncMock()) as loan_log,
        patch.object(
            application_programs.profiles, "log_profile_action", AsyncMock()
        ) as profile_log,
        patch.object(application_programs.file_events, "emit", AsyncMock()) as emit,
    ):
        changed = asyncio.run(
            application_programs._auto_start_underwriting_if_loaded(
                Db(), profile, ["dealer_working_capital"]
            )
        )
        repeated = asyncio.run(
            application_programs._auto_start_underwriting_if_loaded(
                Db(), profile, ["dealer_working_capital"]
            )
        )

    assert changed is True and repeated is False
    assert profile.underwriting_status == "in_underwriting"
    assert profile.underwriting_updated_by_user_id is None
    assert loan.stage == LoanStage.PROCESSING
    loan_log.assert_awaited_once()
    profile_log.assert_awaited_once()
    emit.assert_awaited_once()


@pytest.mark.parametrize("factory", [chat_action_idempotency_key, missing_email_idempotency_key])
def test_delivery_idempotency_keys_are_stable_and_fit_database_column(factory) -> None:
    requirement_key = "custom_requirement_" + ("x" * 300)

    first = factory("profile", requirement_key, "email", 1)
    repeated = factory("profile", requirement_key, "email", 1)
    changed = factory("profile", requirement_key, "email", 2)

    assert first == repeated
    assert first != changed
    assert len(first) <= 160
