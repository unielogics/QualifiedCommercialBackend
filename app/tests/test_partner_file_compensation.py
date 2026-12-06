"""Per-file working compensation is distinct from immutable recorded earnings."""
import json
from decimal import Decimal
from uuid import uuid4

import pytest
from fastapi import HTTPException
from pydantic import ValidationError
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.application_profile import ApplicationProgramSelection
from app.models.application_terms import ApplicationTermSheet
from app.models.coverage_closing import CoverageClosing
from app.models.partner_workspace import (
    PartnerFileCompensationVersion,
    PartnerLedgerEntry,
    PartnerPayable,
)
from app.models.payments import ActualFundingConfirmation
from app.schemas.partner_workspace import (
    FileCompensationPreview,
    FileCompensationWrite,
    Reconcile,
    Settlement,
)
from app.services import partner_file_compensation as pricing
from app.services import partner_workspace as workspace
from app.tests.test_partner_workspace import client, compensated_file, firm, person
from app.tests.test_partner_workspace import db as db
from app.tests.test_partner_workspace import template_database as template_database


async def save(db, setup, *, mode="file_override", method="percent", value="2", basis="funded_principal", collected=None, **extra):
    current = await pricing.read(db, setup.desk, setup.row.id)
    body = {"mode": mode, "program_key": "test_program", "expected_version": current["expected_version"],
        "expected_context": current["expected_context"], "idempotency_key": uuid4(), "reason": "Staff records this file-specific compensation"}
    if mode == "file_override":
        body.update(method=method, value=value, basis=basis,
            require_qc_collected=current["firm_requires_qc_collected"] if collected is None else collected)
    body.update(extra)
    request = FileCompensationWrite(**body)
    return await pricing.write(db, setup.desk, setup.row.id, request), request


async def apply(db, setup, *, key=None, current=None):
    current = current or await pricing.read(db, setup.desk, setup.row.id)
    return await workspace.reconcile(db, setup.desk, setup.row.id, Reconcile(idempotency_key=key or uuid4(),
        reason="Explicitly apply the reviewed saved file compensation terms", apply_current_terms=True,
        expected_terms_version=current["expected_version"], expected_terms_context=current["expected_context"]))


async def earn(db, setup):
    return await workspace.reconcile(db, setup.desk, setup.row.id,
        Reconcile(idempotency_key=uuid4(), reason="Record verified initial earnings under current terms"))


async def pay(db, setup, payable_id, amount, *, kind="payment"):
    payable = await db.get(PartnerPayable, payable_id, populate_existing=True)
    return await workspace.settlement(db, setup.desk, payable.id, Settlement(expected_version=payable.record_version,
        idempotency_key=uuid4(), kind=kind, amount_cents=amount, occurred_on=workspace.today(),
        reference="Verified completed external settlement", reason="Staff records the actual completed payment or reversal"))


async def test_read_preview_do_not_materialize_and_override_is_versioned_idempotent(db):
    setup = await compensated_file(db, require_collection=False)
    initial = await pricing.read(db, setup.desk, setup.row.id)
    assert initial["source"] == "firm_default" and initial["expected_version"] == 0 and initial["projected_cents"] == 100000
    before = json.dumps(setup.profile.deal_budget, sort_keys=True)
    preview = await pricing.preview(db, setup.desk, setup.row.id, FileCompensationPreview(expected_context=initial["expected_context"],
        mode="file_override", program_key="test_program", method="percent", value="2.5", basis="funded_principal", require_qc_collected=False))
    assert preview["projected_cents"] == 250000 and preview["preview"]
    assert await db.scalar(select(func.count()).select_from(PartnerFileCompensationVersion)) == 0
    saved, request = await save(db, setup, value="2.5")
    assert saved["source"] == "file_override" and saved["expected_version"] == 1 and saved["projected_cents"] == 250000
    assert (await pricing.write(db, setup.desk, setup.row.id, request))["deduplicated"]
    with pytest.raises(HTTPException, match="409"):
        await pricing.write(db, setup.desk, setup.row.id, request.model_copy(update={"value": Decimal("3")}))
    with pytest.raises(HTTPException, match="409"):
        await pricing.write(db, setup.desk, setup.row.id, request.model_copy(update={"idempotency_key": uuid4()}))
    assert json.dumps(setup.profile.deal_budget, sort_keys=True) == before
    assert await db.scalar(select(func.count()).select_from(PartnerPayable)) == 0


async def test_zero_is_explicit_waiver_and_restore_is_a_separate_version(db):
    setup = await compensated_file(db, require_collection=False)
    zero, _ = await save(db, setup, value="0")
    assert zero["projected_cents"] == 0 and zero["source"] == "file_override"
    restored, _ = await save(db, setup, mode="firm_default")
    assert restored["expected_version"] == 2 and restored["source"] == "firm_default" and restored["projected_cents"] == 100000
    versions = (await db.scalars(select(PartnerFileCompensationVersion).order_by(PartnerFileCompensationVersion.version))).all()
    assert versions[0].value == 0 and versions[1].value is None


async def test_zero_review_before_any_earning_does_not_freeze_later_explicit_file_pricing(db):
    setup = await compensated_file(db, require_collection=False)
    await save(db, setup, value="0")
    assert (await apply(db, setup))["earned_cents"] == 0
    await save(db, setup, value="2")
    assert (await earn(db, setup))["earned_cents"] == 200000


async def test_staff_can_draft_without_agreement_but_cannot_accrue_without_signed_eligibility(db):
    setup = await compensated_file(db, require_collection=False)
    await workspace.revoke_agreement(db, setup.desk, setup.agreement["id"], "No signed eligible compensation agreement currently applies")
    saved, _ = await save(db, setup, method="fixed", basis="flat", value="650")
    assert saved["projected_cents"] == 65000 and not saved["earning_eligible"]
    assert saved["amendment_target_cents"] is None
    with pytest.raises(HTTPException, match="409"):
        await earn(db, setup)
    assert await db.scalar(select(func.count()).select_from(PartnerLedgerEntry)) == 0


async def test_per_file_pricing_cannot_waive_signed_collection_requirement(db):
    setup = await compensated_file(db, require_collection=True)
    initial = await pricing.read(db, setup.desk, setup.row.id)
    assert initial["firm_requires_qc_collected"] and not initial["earning_eligible"]
    with pytest.raises(HTTPException, match="422"):
        await save(db, setup, collected=False)
    with pytest.raises(HTTPException, match="422"):
        await pricing.preview(db, setup.desk, setup.row.id, FileCompensationPreview(expected_context=initial["expected_context"],
            mode="file_override", program_key="test_program", method="fixed", value="100", basis="flat", require_qc_collected=False))
    saved, _ = await save(db, setup, value="2")
    assert saved["require_qc_collected"] and not saved["earning_eligible"]


async def test_changed_working_terms_do_not_rewrite_or_block_old_settlement_and_explicit_apply_appends(db):
    setup = await compensated_file(db, require_collection=False)
    initial = await earn(db, setup)
    payable = await db.get(PartnerPayable, initial["payable_id"])
    baseline = json.loads(json.dumps(payable.basis_snapshot))
    await pay(db, setup, payable.id, 20000)
    saved, _ = await save(db, setup, value="2")
    assert saved["projected_cents"] == 200000 and saved["earned_cents"] == 100000 and saved["paid_cents"] == 20000
    assert saved["requires_amendment"] and not saved["requires_review"] and saved["amendment_delta_cents"] == 100000
    with pytest.raises(HTTPException, match="409"):
        await earn(db, setup)
    await pay(db, setup, payable.id, 10000)
    with pytest.raises(HTTPException, match="409"):
        await apply(db, setup, current=saved)
    current = await pricing.read(db, setup.desk, setup.row.id)
    key = uuid4()
    amended = await apply(db, setup, key=key, current=current)
    assert amended["earned_cents"] == 200000
    assert (await apply(db, setup, key=key, current=current))["deduplicated"]
    assert payable.basis_snapshot == baseline
    final = await pricing.read(db, setup.desk, setup.row.id)
    assert not final["requires_amendment"] and final["earned_basis"]["version"] == 1 and final["paid_cents"] == 30000


async def test_downward_amendment_never_goes_below_paid_and_explicit_reversals_preserve_history(db):
    setup = await compensated_file(db, require_collection=False)
    original = await earn(db, setup)
    await pay(db, setup, original["payable_id"], 30000)
    await save(db, setup, method="fixed", basis="flat", value="500")
    assert (await apply(db, setup))["earned_cents"] == 50000
    await save(db, setup, method="fixed", basis="flat", value="100")
    with pytest.raises(HTTPException, match="409"):
        await apply(db, setup)
    await pay(db, setup, original["payable_id"], 25000, kind="payment_reversal")
    assert (await apply(db, setup))["earned_cents"] == 10000
    entries = (await db.scalars(select(PartnerLedgerEntry).where(PartnerLedgerEntry.payable_id == original["payable_id"]))).all()
    assert workspace.ledger_totals(entries) == (10000, 5000)
    assert sorted(item.amount_cents for item in entries if item.kind == "earning_reversal") == [40000, 50000]
    assert next(item for item in entries if item.kind == "earned").amount_cents == 100000


async def test_same_dollar_new_basis_has_auditable_zero_amendment_and_no_double_accrual(db):
    setup = await compensated_file(db, require_collection=False)
    original = await earn(db, setup)
    await save(db, setup, method="fixed", basis="flat", value="1000")
    assert (await apply(db, setup))["earned_cents"] == 100000
    state = await pricing.read(db, setup.desk, setup.row.id)
    assert not state["requires_amendment"] and state["earned_basis"]["method"] == "fixed"
    assert (await apply(db, setup))["earned_cents"] == 100000
    entries = (await db.scalars(select(PartnerLedgerEntry).where(PartnerLedgerEntry.payable_id == original["payable_id"]))).all()
    assert workspace.ledger_totals(entries) == (100000, 0)
    assert all(item.amount_cents == 0 for item in entries if item.kind == "terms_amended")


async def test_new_funding_cycle_cannot_be_amended_into_old_payable(db):
    setup = await compensated_file(db, require_collection=False)
    original = await earn(db, setup)
    setup.funding.superseded_at = workspace.now()
    await db.flush()
    db.add(ActualFundingConfirmation(application_profile_id=setup.profile.id, version=2, actual_funded_amount=150000,
        actual_funding_date=workspace.today(), funding_party_name="Different funding cycle", confirmed_at=workspace.now()))
    await db.flush()
    saved, _ = await save(db, setup, value="3")
    assert saved["requires_review"] and saved["amendment_target_cents"] is None
    with pytest.raises(HTTPException, match="409"):
        await apply(db, setup)
    assert (await db.get(PartnerPayable, original["payable_id"])).basis_snapshot["funding_confirmation_id"] == str(setup.funding.id)


async def test_unfunded_saved_percentage_follows_same_program_draft_amount_changes_but_stale_edit_rejected(db):
    setup = await compensated_file(db, require_collection=False)
    setup.funding.superseded_at = workspace.now()
    setup.profile.underwriting_status = "approved"
    setup.profile.financial_plan = {"new_loan_amount": 80000}
    await db.flush()
    saved, request = await save(db, setup, value="2")
    assert saved["projected_cents"] == 160000
    setup.profile.financial_plan = {"new_loan_amount": 120000}
    await db.flush()
    current = await pricing.read(db, setup.desk, setup.row.id)
    assert current["value"] == 2 and current["projected_cents"] == 240000 and not current["requires_review"]
    with pytest.raises(HTTPException, match="409"):
        await pricing.write(db, setup.desk, setup.row.id, request.model_copy(update={"expected_version": 1,
            "expected_context": saved["expected_context"], "idempotency_key": uuid4(), "value": Decimal("3")}))


async def test_changed_program_keeps_saved_values_visible_without_using_unrelated_agreement(db):
    setup = await compensated_file(db, require_collection=False)
    await save(db, setup, value="2")
    setup.row.intake_state = {"requested_funding_program": {"program_key": "other_program", "name": "Other"}}
    await db.flush()
    state = await pricing.read(db, setup.desk, setup.row.id)
    assert state["value"] == 2 and state["projected_cents"] is None and state["requires_review"]
    assert not state["earning_eligible"]


async def test_selected_alternative_program_cannot_accrue_for_different_actual_client_terms(db):
    setup = await compensated_file(db, require_collection=False)
    sheet = ApplicationTermSheet(profile_id=setup.profile.id, version=1, program_key="funded_program", program_name="Actual funded program",
        amount=100000, apr_pct=0, term_months=12, funder_type="other", funder_name=setup.funding.funding_party_name,
        repayment_frequency="monthly", payments_per_year=12, debt_service_treatment="additive", periodic_payment=9000,
        payment_count=12, annual_new_debt_service=108000, cash_flow_label="Reviewed earnings", dscr_method="cash_flow",
        dscr_status="reviewed", dscr_explanation="Synthetic reviewed basis", dscr_source="Reviewed",
        expiration_days=30, closing_estimate_days=2)
    db.add(sheet)
    await db.flush()
    facility = CoverageClosing(profile_id=setup.profile.id, term_kind="application_term_sheet", term_sheet_id=sheet.id,
        term_sheet_version=1, offer_item_id=uuid4(), decision_at=workspace.now(), terms={"amount": 100000}, payoffs=[],
        status="closed", closing_date=setup.funding.actual_funding_date, closed_at=workspace.now(),
        creditor_name=setup.funding.funding_party_name, funding_confirmation_id=setup.funding.id)
    db.add(facility)
    for key in ("test_program", "funded_program"):
        db.add(ApplicationProgramSelection(profile_id=setup.profile.id, program_key=key, program_name=key))
    setup.profile.accepted_terms_ref = {"kind": "application_term_sheet", "id": str(sheet.id), "version": 1}
    await db.flush()
    state, _ = await save(db, setup, value="2")
    assert state["projected_cents"] == 200000 and state["requires_review"] and not state["earning_eligible"]
    with pytest.raises(HTTPException, match="409"):
        await earn(db, setup)
    assert await db.scalar(select(func.count()).select_from(PartnerLedgerEntry)) == 0


async def test_unknown_amount_stays_unknown_percentage_zero_and_flat_remain_real_values(db):
    setup = await compensated_file(db, require_collection=False)
    setup.funding.superseded_at = workspace.now()
    setup.profile.underwriting_status = "approved"
    setup.profile.underwriting_accepted_amount = setup.profile.underwriting_approved_amount = setup.profile.underwriting_funded_amount = None
    setup.row.requested_loan_amount = None
    setup.row.intake_state = {"requested_funding_program": {"program_key": "test_program"}}
    await db.flush()
    percent, _ = await save(db, setup, value="2")
    assert percent["basis_amount_cents"] is None and percent["projected_cents"] is None
    zero, _ = await save(db, setup, value="0")
    assert zero["projected_cents"] == 0 and zero["basis_amount_cents"] is None
    flat, _ = await save(db, setup, method="fixed", basis="flat", value="650")
    assert flat["projected_cents"] == 65000 and flat["amount_basis"] == "flat" and not flat["earning_eligible"]


async def test_foreign_qc_fee_projection_is_not_labeled_usd_compensation_base(db):
    setup = await compensated_file(db, require_collection=False)
    setup.profile.deal_budget = {**setup.profile.deal_budget, "currency": "EUR"}
    await db.flush()
    state, _ = await save(db, setup, basis="qc_collected_fees", value="20")
    assert state["basis_amount_cents"] is None and state["projected_cents"] is None and not state["earning_eligible"]
    assert state["amendment_target_cents"] is None


async def test_historical_decimal_format_does_not_invent_an_amendment(db):
    setup = await compensated_file(db, require_collection=False)
    ack = await earn(db, setup)
    payable = await db.get(PartnerPayable, ack["payable_id"])
    payable.basis_snapshot = {**payable.basis_snapshot, "value": "1.0000"}
    entry = await db.scalar(select(PartnerLedgerEntry).where(PartnerLedgerEntry.payable_id == payable.id))
    entry.compensation_snapshot = None  # Represents records issued before this additive migration.
    await db.flush()
    state = await pricing.read(db, setup.desk, setup.row.id)
    assert not state["requires_amendment"] and state["earned_cents"] == 100000


async def test_equal_timestamp_amendments_use_monotonic_payable_revision(db, monkeypatch):
    setup = await compensated_file(db, require_collection=False)
    clock = workspace.now()
    monkeypatch.setattr(workspace, "now", lambda: clock)
    ack = await earn(db, setup)
    await save(db, setup, method="fixed", basis="flat", value="1000")
    await apply(db, setup)
    await save(db, setup, method="fixed", basis="flat", value="1500")
    await apply(db, setup)
    state = await pricing.read(db, setup.desk, setup.row.id)
    assert state["earned_cents"] == 150000 and state["earned_basis"]["value"] == "1.5E+3" and not state["requires_amendment"]
    rows = (await db.scalars(select(PartnerLedgerEntry).where(PartnerLedgerEntry.payable_id == ack["payable_id"]))).all()
    assert len({item.created_at for item in rows}) == 1
    versions = [item.compensation_snapshot["applied_payable_version"] for item in rows]
    assert len(set(versions)) == len(versions)


async def test_held_file_terms_and_stale_edit_see_new_revision_and_lost_ack_reports_current(db):
    setup = await compensated_file(db, require_collection=False)
    first, original_request = await save(db, setup, value="2")
    await db.commit()
    held = await db.scalar(select(PartnerFileCompensationVersion).where(PartnerFileCompensationVersion.intake_id == setup.row.id))
    async with AsyncSession(db.bind, expire_on_commit=False) as other:
        second, _ = await save(other, setup, value="3")
        await other.commit()
    assert held.version == 1 and second["expected_version"] == 2
    with pytest.raises(HTTPException, match="409"):
        await pricing.write(db, setup.desk, setup.row.id, original_request.model_copy(update={
            "expected_version": first["expected_version"], "expected_context": first["expected_context"],
            "value": Decimal("4"), "idempotency_key": uuid4()}))
    replay = await pricing.write(db, setup.desk, setup.row.id, original_request)
    assert replay["deduplicated"] and replay["saved_version"] == 1 and replay["expected_version"] == 2 and replay["value"] == 3


async def test_held_payable_after_other_settlement_invalidates_pricing_write_and_amendment_context(db):
    setup = await compensated_file(db, require_collection=False)
    earned = await earn(db, setup)
    saved, request = await save(db, setup, value="2")
    await db.commit()
    held = await db.get(PartnerPayable, earned["payable_id"])
    old_version = held.record_version
    async with AsyncSession(db.bind, expire_on_commit=False) as other:
        await pay(other, setup, held.id, 10000)
        await other.commit()
    assert held.record_version == old_version
    with pytest.raises(HTTPException, match="409"):
        await apply(db, setup, current=saved)
    with pytest.raises(HTTPException, match="409"):
        await pricing.write(db, setup.desk, setup.row.id, request.model_copy(update={"expected_version": 1,
            "expected_context": saved["expected_context"], "idempotency_key": uuid4(), "value": Decimal("3")}))
    current = await pricing.read(db, setup.desk, setup.row.id)
    assert held.record_version > old_version and current["paid_cents"] == 10000 and current["earned_cents"] == 100000


async def test_partner_admin_collaborator_and_cross_firm_cannot_configure_or_read_private_preview(db):
    setup = await compensated_file(db, require_collection=False)
    other_firm = await firm(db, "Unrelated firm")
    outsider = await person(db, other_firm, admin=True)
    for actor in (setup.owner, outsider):
        with pytest.raises(HTTPException, match="403"):
            await pricing.read(db, actor, setup.row.id)
        async with client(db, actor) as api:
            assert (await api.get(f"/partner-workspace/leads/{setup.row.id}/compensation")).status_code == 403
    public = workspace.public_earnings(await workspace.earnings(db, setup.owner))
    assert not any(key.startswith("_") for key in public["items"][0])
    assert "_principal_basis" not in json.dumps(public, default=str)


@pytest.mark.parametrize("method,basis,value", [("fixed", "flat", "1.001"), ("percent", "funded_principal", "1.23456"),
    ("percent", "flat", "1"), ("fixed", "funded_principal", "100"), ("percent", "funded_principal", True)])
def test_file_pricing_rejects_precision_boolean_and_wrong_basis(method, basis, value):
    with pytest.raises(ValidationError):
        FileCompensationPreview(expected_context="a" * 64, mode="file_override", program_key="test_program",
            method=method, basis=basis, value=value, require_qc_collected=True)
