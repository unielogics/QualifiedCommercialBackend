"""Real ORM/API isolation, firm operations and agreement-based payable accounting."""
import json
from datetime import timedelta
from decimal import Decimal
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI, HTTPException
from pydantic import ValidationError
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.sql.elements import BinaryExpression

from app.db import get_db
from app.deps import get_current_user
from app.enums import ContractSubjectType, ContractType, Role
from app.models.application_profile import ApplicationProfile
from app.models.bucket import Bucket, BucketFile
from app.models.contract_agreement import ContractAgreement
from app.models.funding_program import FundingProgramCatalog
from app.models.partner_workspace import (
    PartnerFileLink,
    PartnerFirmVault,
    PartnerLedgerEntry,
    PartnerPayable,
)
from app.models.payments import (
    ActualFundingConfirmation,
    BankDirectFeeReceipt,
    FeeObligation,
    PaymentRefund,
    PaymentTransfer,
)
from app.models.public_underwriting_intake import PublicUnderwritingIntake as Intake
from app.models.referral_partner_company import ReferralPartnerCompany
from app.models.user import User
from app.routers.partner_workspace import router
from app.schemas.partner_workspace import (
    AgreementCreate,
    CollectionBindingCreate,
    LeadPatch,
    MemberInvite,
    MemberPatch,
    ProspectCreate,
    ProspectPatch,
    Reconcile,
    Settlement,
)
from app.services import partner_workspace as service
from app.tests._sqlite_schema import sqlite_session, sqlite_template
from app.tests.test_canonical_fee_economics import cost


@compiles(BinaryExpression, "sqlite")
def sqlite_exact_uuid_membership(element, compiler, **kw):
    # Production uses exact PostgreSQL JSONB array containment. Test SQLite
    # against exact array values, never a substring/prefix approximation.
    if getattr(element.operator, "opstring", None) == "@>":
        return "EXISTS (SELECT1 FROM json_each(".replace("SELECT1", "SELECT 1") + compiler.process(element.left, **kw) + ") AS member WHERE member.value=json_extract(" + compiler.process(element.right, **kw) + ",'$[0]'))"
    return compiler.visit_binary(element, **kw)


@pytest.fixture(scope="module")
def template_database(tmp_path_factory):
    return sqlite_template(tmp_path_factory, "partner_workspace")


@pytest.fixture
async def db(template_database, tmp_path):
    async with sqlite_session(template_database, tmp_path) as session:
        yield session


async def firm(db, name):
    row = ReferralPartnerCompany(id=uuid4(), name=name)
    db.add(row)
    await db.flush()
    return row


async def person(db, company=None, *, admin=False, role=Role.PROFESSIONAL_REFERRAL_PARTNER):
    row = User(id=uuid4(), email=f"{uuid4().hex}@example.test", name="Synthetic partner", role=role,
        referral_partner_company_id=company.id if company else None, referral_partner_company_admin=admin)
    db.add(row)
    await db.flush()
    if company:
        for kind, subject, identity in ((ContractType.PLATFORM_ACCESS, ContractSubjectType.USER, row.id),
                (ContractType.REFERRAL_PROTECTION, ContractSubjectType.COMPANY, company.id)):
            db.add(ContractAgreement(contract_type=kind, contract_number=uuid4().hex,
                subject_type=subject, subject_id=identity, field_values={}, document_version="test",
                document_hash="a" * 64, typed_name="Synthetic signer", esign_consent=True, signed_at=service.now()))
        await db.flush()
    return row


async def lead(db, owner, **changes):
    room = Bucket(id=uuid4(), name="Synthetic client room")
    row = Intake(id=uuid4(), bucket_id=room.id, broker_id=owner.id, source_user_id=owner.id,
        referral_partner_company_id=owner.referral_partner_company_id, full_name="Client name", business_name="Client business",
        email=f"{uuid4().hex}@client.test", token_hash=uuid4().hex, requested_loan_amount=100000,
        intake_state={"requested_funding_program": {"program_key": "test_program", "name": "Test"}}, **changes)
    db.add_all([room, row])
    await db.flush()
    return row


def client(db, user):
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_db] = lambda: db
    app.dependency_overrides[get_current_user] = lambda: user
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")


async def compensated_file(db, *, method="percent", value=1, require_collection=True):
    company = await firm(db, "Firm " + uuid4().hex)
    owner = await person(db, company, admin=True)
    desk = await person(db, role=Role.SUPER_ADMIN)
    row = await lead(db, owner)
    await service.register_created_file(db, row, owner)
    profile = ApplicationProfile(intake_id=row.id, primary_bucket_id=row.bucket_id, underwriting_status="closed_won",
        underwriting_accepted_amount=100000, underwriting_funded_amount=100000, financial_plan={},
        deal_budget={"revision": 1, "currency": "USD", "rows": [cost(method="percent", value=4)]})
    db.add(profile)
    await db.flush()
    funding = ActualFundingConfirmation(application_profile_id=profile.id, version=1, actual_funded_amount=100000,
        actual_funding_date=service.today(), funding_party_name="Verified synthetic funder", confirmed_at=service.now(),
        confirmed_by_user_id=desk.id)
    db.add(funding)
    if not await db.scalar(select(FundingProgramCatalog.id).where(FundingProgramCatalog.program_key == "test_program")):
        db.add(FundingProgramCatalog(program_key="test_program", public_slug=uuid4().hex, name="Test program"))
    vault = await service.agreement_vault(db, desk, company.id)
    pdf = BucketFile(bucket_id=vault["bucket_id"], file_name="Signed compensation.pdf", s3_key="private/synthetic.pdf",
        content_hash="a" * 64, content_type="application/pdf", size_bytes=100, status="uploaded")
    db.add(pdf)
    await db.flush()
    agreement = await service.approve_agreement(db, desk, AgreementCreate(company_id=company.id, program_key="test_program",
        signed_document_file_id=pdf.id, expected_content_hash=pdf.content_hash, signed_on=service.today(),
        effective_from=service.today(), method=method, basis="flat" if method == "fixed" else "funded_principal",
        value=value, require_qc_collected=require_collection, eligibility_confirmed=True, signed_agreement_reviewed=True,
        reason="Reviewed the signed firm agreement and product eligibility"))
    obligation = FeeObligation(application_profile_id=profile.id, version=1, record_version=1, gross_fee_cents=400000,
        origination_fee_cents=400000, bank_direct_cents=400000, status="collected", currency="usd", economics_snapshot={})
    db.add(obligation)
    await db.flush()
    db.add(BankDirectFeeReceipt(obligation_id=obligation.id, amount_cents=400000, received_on=service.today(), reference="BANK1"))
    await db.commit()
    return NS(company=company, owner=owner, desk=desk, row=row, profile=profile, funding=funding,
        obligation=obligation, agreement=agreement, pdf=pdf)


async def bind(db, setup):
    return await service.bind_collection(db, setup.desk, setup.row.id, CollectionBindingCreate(
        funding_confirmation_id=setup.funding.id, expected_funding_version=setup.funding.version,
        fee_obligation_id=setup.obligation.id, expected_obligation_version=setup.obligation.record_version,
        idempotency_key=uuid4(), eligibility_confirmed=True, reason="Reviewed exact funding and settled fee source"))


async def test_admin_own_assigned_and_cross_firm_visibility_are_exact(db):
    first, second = await firm(db, "Firm A"), await firm(db, "Firm B")
    admin, owner, colleague, outsider = await person(db, first, admin=True), await person(db, first), await person(db, first), await person(db, second, admin=True)
    row = await lead(db, owner)
    link = await service.register_created_file(db, row, owner)
    await db.commit()
    assert await service.allowed(db, row, admin)
    assert await service.allowed(db, row, owner)
    assert not await service.allowed(db, row, colleague)
    assert not await service.allowed(db, row, outsider)
    link.collaborator_ids = [str(colleague.id)]
    await db.flush()
    assert await service.allowed(db, row, colleague)
    # A forged/moved mutable owner pointer cannot override the frozen firm.
    row.broker_id = outsider.id
    await db.flush()
    assert not await service.allowed(db, row, outsider)
    colleague.account_status = "suspended"
    assert not await service.allowed(db, row, colleague)


async def test_reassignment_preserves_origin_and_optimistic_version(db):
    company = await firm(db, "Reassignment")
    admin, old, new = await person(db, company, admin=True), await person(db, company), await person(db, company)
    row = await lead(db, old)
    link = await service.register_created_file(db, row, old)
    await db.commit()
    await service.patch_lead(db, admin, row.id, LeadPatch(expected_version=1, assigned_user_id=new.id, reason="Staff handoff"))
    assert link.origin_user_id == old.id and link.origin_company_id == company.id and row.broker_id == new.id
    with pytest.raises(HTTPException, match="409"):
        await service.patch_lead(db, admin, row.id, LeadPatch(expected_version=1, archived=True, reason="Old draft"))
    assert not await service.allowed(db, row, old) and await service.allowed(db, row, new)
    with pytest.raises(HTTPException):
        await service.patch_lead(db, new, row.id, LeadPatch(expected_version=2, assigned_user_id=old.id, reason="Not admin"))


async def test_prospect_partial_idempotence_conversion_and_global_filters(db):
    company = await firm(db, "Prospects")
    owner = await person(db, company, admin=True)
    body = ProspectCreate(idempotency_key=uuid4(), contact_name="Prospect only", follow_up_on=service.today())
    first = await service.create_prospect(db, owner, body)
    retry = await service.create_prospect(db, owner, body)
    assert first.id == retry.id and not first.converted_intake_id
    assert await db.scalar(select(func.count()).select_from(Intake)) == 0
    await service.patch_prospect(db, owner, first.id, ProspectPatch(expected_version=1, status="contacted"))
    assert (await service.prospects(db, owner, follow_up="due"))["total"] == 1
    assert (await service.prospects(db, owner, follow_up="upcoming"))["total"] == 0
    row = await lead(db, owner)
    await service.link_converted_prospect(db, first.id, row, owner)
    result = (await service.prospects(db, owner, status="converted"))["items"][0]
    assert result.converted_intake_id == row.id and result.status == "converted"
    with pytest.raises(HTTPException):
        await service.patch_prospect(db, owner, first.id, ProspectPatch(expected_version=result.expected_version, contact_name="Wrong"))


async def test_deactivation_requires_handoff_and_does_not_move_origin(db):
    company = await firm(db, "Handoff")
    admin, old, new = await person(db, company, admin=True), await person(db, company), await person(db, company)
    row = await lead(db, old)
    link = await service.register_created_file(db, row, old)
    await db.commit()
    with pytest.raises(HTTPException):
        await service.deactivate_member(db, admin, old.id, MemberPatch(active=False))
    await service.deactivate_member(db, admin, old.id, MemberPatch(active=False, handoff_user_id=new.id))
    assert old.account_status == "suspended" and link.assigned_user_id == new.id and link.origin_user_id == old.id
    assert not await service.allowed(db, row, old)


async def test_no_agreement_means_unavailable_partner_income_and_no_write(db):
    company = await firm(db, "No agreement")
    owner = await person(db, company, admin=True)
    row = await lead(db, owner)
    await db.commit()
    value = await service.earnings(db, owner)
    item = value["items"][0]
    assert item["agreement_status"] == "pending_agreement" and item["projected_cents"] is None
    assert item["earned_cents"] == item["paid_cents"] == 0 and value["summary"]["projected_cents"] is None
    assert await db.scalar(select(func.count()).select_from(PartnerPayable)) == 0
    assert not db.new and not db.dirty and not db.deleted
    assert not await db.scalar(select(PartnerFileLink).where(PartnerFileLink.intake_id == row.id))


async def test_verified_funding_requires_exact_collection_binding_then_records_idempotent_earnings(db):
    setup = await compensated_file(db)
    before = json.dumps(setup.profile.deal_budget, sort_keys=True)
    result = await service.earnings(db, setup.owner)
    assert result["items"][0]["projected_cents"] == 100000 and result["items"][0]["_target_cents"] is None
    await bind(db, setup)
    body = Reconcile(idempotency_key=uuid4(), reason="Verified signed policy, funding and collected QC fees")
    result = await service.reconcile(db, setup.desk, setup.row.id, body)
    assert result["earned_cents"] == 100000
    retry = await service.reconcile(db, setup.desk, setup.row.id, body)
    assert retry["deduplicated"] and retry["entry_id"] == result["entry_id"]
    assert json.dumps(setup.profile.deal_budget, sort_keys=True) == before
    with pytest.raises(HTTPException):
        await service.reconcile(db, setup.owner, setup.row.id, body)


async def test_manual_settlement_reversals_cannot_overpay_and_retry_does_not_duplicate(db):
    setup = await compensated_file(db, require_collection=False)
    ack = await service.reconcile(db, setup.desk, setup.row.id, Reconcile(idempotency_key=uuid4(), reason="Verified funding-only agreement"))
    request = Settlement(expected_version=ack["expected_version"], idempotency_key=uuid4(), kind="payment", amount_cents=60000,
        occurred_on=service.today(), reference="External bank confirmation", reason="Recorded completed external settlement")
    first = await service.settlement(db, setup.desk, ack["payable_id"], request)
    assert (await service.settlement(db, setup.desk, ack["payable_id"], request))["deduplicated"]
    for kind, amount in (("payment", 50000), ("payment_reversal", 70000), ("earning_reversal", 50000)):
        with pytest.raises(HTTPException):
            await service.settlement(db, setup.desk, ack["payable_id"], request.model_copy(update={"kind": kind,
                "amount_cents": amount, "expected_version": first["expected_version"], "idempotency_key": uuid4()}))
    values = service.public_earnings(await service.earnings(db, setup.owner))
    assert values["summary"]["earned_cents"] == 100000 and values["summary"]["paid_cents"] == 60000
    assert values["summary"]["outstanding_cents"] == 40000
    assert not any(key.startswith("_") for key in values["items"][0])


async def test_settlement_refreshes_held_payable_before_checking_expected_version(db):
    setup = await compensated_file(db, require_collection=False)
    ack = await service.reconcile(db, setup.desk, setup.row.id,
        Reconcile(idempotency_key=uuid4(), reason="Earn the original exact funding"))
    await db.commit()
    held = await db.get(PartnerPayable, ack["payable_id"])
    old_version = held.record_version
    other_payload = Settlement(expected_version=old_version, idempotency_key=uuid4(), kind="payment", amount_cents=10000,
        occurred_on=service.today(), reference="Other settled payment", reason="Another desk session records external settlement")
    # Preserve the first session's already-loaded object while a real second
    # session commits. SQLite tests identity refresh, not PG lock scheduling.
    async with AsyncSession(db.bind, expire_on_commit=False) as other:
        newer = await service.settlement(other, setup.desk, held.id, other_payload)
        await other.commit()
    assert held.record_version == old_version
    with pytest.raises(HTTPException, match="409"):
        await service.settlement(db, setup.desk, held.id, other_payload.model_copy(update={
            "idempotency_key": uuid4(), "reference": "Stale second payment", "amount_cents": 5000}))
    assert held.record_version == newer["expected_version"]
    entries = (await db.scalars(select(PartnerLedgerEntry).where(PartnerLedgerEntry.payable_id == held.id))).all()
    assert service.ledger_totals(entries) == (100000, 10000) and len(entries) == 2


async def test_signed_proof_changed_revocation_and_new_proposal_do_not_create_income(db):
    setup = await compensated_file(db, require_collection=False)
    setup.pdf.content_hash = "b" * 64
    await db.flush()
    with pytest.raises(HTTPException):
        await service.reconcile(db, setup.desk, setup.row.id, Reconcile(idempotency_key=uuid4(), reason="Stale signed proof"))
    setup.pdf.content_hash = "a" * 64
    setup.profile.financial_plan = {"new_loan_amount": 200000}
    await db.flush()
    ack = await service.reconcile(db, setup.desk, setup.row.id, Reconcile(idempotency_key=uuid4(), reason="New proposal is not funding"))
    assert ack["earned_cents"] == 0
    await service.revoke_agreement(db, setup.desk, setup.agreement["id"], "Eligibility no longer approved")
    with pytest.raises(HTTPException):
        await service.reconcile(db, setup.desk, setup.row.id, Reconcile(idempotency_key=uuid4(), reason="Revoked agreement cannot accrue"))


async def test_staff_vault_is_unlinked_and_partner_cannot_read_evidence(db):
    setup = await compensated_file(db)
    vault = await db.get(PartnerFirmVault, setup.company.id)
    assert vault.bucket_id != setup.row.bucket_id
    with pytest.raises(HTTPException):
        await service.agreement_evidence(db, setup.owner, setup.company.id)
    async with client(db, setup.owner) as api:
        assert (await api.get("/partner-workspace/companies")).status_code == 403
        assert (await api.post("/partner-workspace/agreements", json={})).status_code == 422
        assert (await api.get(f"/partner-workspace/leads/{setup.row.id}")).status_code == 200
    assert (await service.agreement_evidence(db, setup.desk, setup.company.id))["items"][0]["id"] == setup.pdf.id


@pytest.mark.parametrize("method,basis,value,principal,qc,expected", [
    ("percent", "funded_principal", "1.5", 100000, 99999, 150000),
    ("percent", "qc_collected_fees", "20", 100000, 4000, 80000),
    ("fixed", "flat", "650", None, None, 65000),
    ("percent", "funded_principal", "0", None, None, 0),
    ("percent", "funded_principal", "1", None, None, None),
])
def test_compensation_uses_only_explicit_agreement_basis(method, basis, value, principal, qc, expected):
    assert service.compensation_cents(NS(method=method, basis=basis, value=Decimal(value)), principal=principal, qc_fees=qc) == expected


def test_inputs_reject_implicit_invitation_and_forged_rate_fields():
    with pytest.raises(ValidationError):
        MemberInvite(name="Colleague", email="colleague@example.test")
    with pytest.raises(ValidationError):
        LeadPatch(expected_version=1, reason="Cannot set own rate", compensation_rate=3)
    with pytest.raises(ValidationError):
        ProspectCreate(idempotency_key=uuid4())


async def test_stale_collection_version_and_wrong_profile_cannot_bind_or_earn(db):
    setup = await compensated_file(db)
    body = CollectionBindingCreate(funding_confirmation_id=setup.funding.id, expected_funding_version=1,
        fee_obligation_id=setup.obligation.id, expected_obligation_version=99, eligibility_confirmed=True,
        idempotency_key=uuid4(), reason="Review exact collected source")
    with pytest.raises(HTTPException):
        await service.bind_collection(db, setup.desk, setup.row.id, body)
    other = await person(db, setup.company)
    unrelated = await lead(db, other)
    with pytest.raises(HTTPException):
        await service.bind_collection(db, setup.desk, unrelated.id, body.model_copy(update={"expected_obligation_version": 1}))
    await bind(db, setup)
    setup.obligation.record_version += 1
    await db.flush()
    result = await service.earnings(db, setup.owner)
    assert result["items"][0]["_target_cents"] is None


async def test_refunds_returns_and_deferred_zero_are_not_collected_income(db):
    setup = await compensated_file(db)
    receipt = await db.scalar(select(BankDirectFeeReceipt).where(BankDirectFeeReceipt.obligation_id == setup.obligation.id))
    receipt.amount_cents = 200000
    setup.obligation.bank_direct_cents = setup.obligation.client_ach_cents = 200000
    setup.obligation.origination_client_ach_cents = 200000
    transfer = PaymentTransfer(application_profile_id=setup.profile.id, fee_obligation_id=setup.obligation.id,
        funding_source_id=uuid4(), mandate_id=uuid4(), idempotency_key=uuid4().hex,
        amount_cents=200000, ach_class="ccd", status="funds_available")
    db.add(transfer)
    await db.flush()
    facts = (await service.collection_facts(db, [setup.profile.id]))[setup.profile.id]
    assert facts[0]["collected_cents"] == 400000 and facts[0]["complete"]
    db.add(PaymentRefund(transfer_id=transfer.id, amount_cents=50000, status="completed",
        reason="Completed refund", idempotency_key=uuid4().hex, operation_fingerprint="f" * 64,
        provider_idempotency_key=uuid4().hex))
    await db.flush()
    facts = (await service.collection_facts(db, [setup.profile.id]))[setup.profile.id]
    assert facts[0]["collected_cents"] == 350000 and not facts[0]["complete"]
    transfer.status = "returned"
    await db.flush()
    assert (await service.collection_facts(db, [setup.profile.id]))[setup.profile.id][0]["collected_cents"] == 200000
    await db.delete(receipt)
    setup.obligation.bank_direct_cents = setup.obligation.client_ach_cents = 0
    setup.obligation.origination_client_ach_cents = 0
    setup.obligation.deferred_cents = setup.obligation.gross_fee_cents
    await db.flush()
    facts = (await service.collection_facts(db, [setup.profile.id]))[setup.profile.id]
    assert facts[0]["collected_cents"] == 0 and not facts[0]["complete"]


async def test_funding_correction_cannot_reuse_old_collection_binding(db):
    setup = await compensated_file(db)
    await bind(db, setup)
    setup.funding.superseded_at = service.now()
    await db.flush()
    db.add(ActualFundingConfirmation(application_profile_id=setup.profile.id, version=2, actual_funded_amount=120000,
        actual_funding_date=service.today(), funding_party_name="Corrected funder", confirmed_at=service.now()))
    await db.flush()
    result = await service.earnings(db, setup.owner)
    assert result["items"][0]["_target_cents"] is None


@pytest.mark.parametrize("change", ["new_funding", "program"])
async def test_earned_baseline_cannot_be_reused_for_a_new_funding_cycle(db, change):
    setup = await compensated_file(db, require_collection=False)
    ack = await service.reconcile(db, setup.desk, setup.row.id,
        Reconcile(idempotency_key=uuid4(), reason="Accrue this exact verified original funding"))
    payable = await db.get(PartnerPayable, ack["payable_id"])
    baseline = json.loads(json.dumps(payable.basis_snapshot))
    if change == "new_funding":
        setup.funding.superseded_at = service.now()
        await db.flush()
        db.add(ActualFundingConfirmation(application_profile_id=setup.profile.id, version=2,
            actual_funded_amount=150000, actual_funding_date=service.today(), funding_party_name="New funding cycle",
            confirmed_at=service.now()))
    else:
        setup.row.intake_state = {"requested_funding_program": {"program_key": "other_program", "name": "Other"}}
    await db.flush()
    result = await service.earnings(db, setup.owner)
    item = result["items"][0]
    assert item["requires_review"] and item["earned_cents"] == 100000 and item["_target_cents"] is None
    with pytest.raises(HTTPException, match="409"):
        await service.reconcile(db, setup.desk, setup.row.id,
            Reconcile(idempotency_key=uuid4(), reason="Do not add a new cycle to old entitlement"))
    with pytest.raises(HTTPException, match="409"):
        await service.settlement(db, setup.desk, payable.id, Settlement(expected_version=ack["expected_version"],
            idempotency_key=uuid4(), kind="payment", amount_cents=1, occurred_on=service.today(), reference="External",
            reason="Cannot settle unreviewed changed funding cycle"))
    assert payable.basis_snapshot == baseline
    assert len((await db.scalars(select(PartnerLedgerEntry).where(PartnerLedgerEntry.payable_id == payable.id))).all()) == 1


async def test_reconcile_retains_first_earned_snapshot_on_same_cycle_retry(db):
    setup = await compensated_file(db, require_collection=False)
    first = await service.reconcile(db, setup.desk, setup.row.id, Reconcile(idempotency_key=uuid4(), reason="Original earnings baseline"))
    payable = await db.get(PartnerPayable, first["payable_id"])
    baseline = json.loads(json.dumps(payable.basis_snapshot))
    second = await service.reconcile(db, setup.desk, setup.row.id,
        Reconcile(idempotency_key=uuid4(), reason="Reviewed the same financing a second time"))
    assert second["earned_cents"] == 100000 and payable.basis_snapshot == baseline


async def test_legacy_broker_assignment_does_not_create_a_fake_firm(db):
    old = await person(db, role=Role.BROKER)
    new = await person(db, role=Role.BROKER)
    desk = await person(db, role=Role.SUPER_ADMIN)
    row = await lead(db, old)
    assert await service.preserve_assignment_origin(db, row, desk) is None
    row.broker_id = new.id
    assert await service.sync_assignment(db, row, desk) is None
    assert await db.get(PartnerFileLink, row.id) is None
    assert await service.allowed(db, row, new) and not await service.allowed(db, row, old)


async def test_percentage_agreement_roundtrips_exact_declared_precision(db):
    setup = await compensated_file(db, value=Decimal("1.2345"), require_collection=False)
    from app.models.partner_workspace import PartnerCompensationAgreement
    stored = await db.get(PartnerCompensationAgreement, setup.agreement["id"])
    assert stored.value == Decimal("1.2345")
    assert (await service.reconcile(db, setup.desk, setup.row.id,
        Reconcile(idempotency_key=uuid4(), reason="Verified precision without silent rate rounding")))["earned_cents"] == 123450
    with pytest.raises(ValidationError, match="four decimal"):
        AgreementCreate(company_id=setup.company.id, program_key="test_program", signed_document_file_id=setup.pdf.id,
            expected_content_hash=setup.pdf.content_hash, signed_on=service.today(), effective_from=service.today(),
            method="percent", basis="funded_principal", value="1.234567", eligibility_confirmed=True,
            signed_agreement_reviewed=True, reason="Reject precision that the signed-rate storage cannot retain")


async def test_multiple_obligation_facts_are_retained_by_exact_source_not_last_row():
    profile_id = uuid4()
    first, second = uuid4(), uuid4()
    def obligation(identity, amount):
        return NS(id=identity, application_profile_id=profile_id, currency="usd", gross_fee_cents=amount,
            deferred_cents=0, waived_cents=0, record_version=2, production_package_id=None, version=1,
            agreement_reference=None, agreement_document_id=None, created_at=service.now())
    def scalar_rows(values):
        return NS(all=lambda: values)
    db = NS(scalars=AsyncMock(side_effect=[scalar_rows([obligation(first, 1000), obligation(second, 2000)]), scalar_rows([])]),
        execute=AsyncMock(side_effect=[scalar_rows([(first, 1000), (second, 2000)]), scalar_rows([])]))
    facts = (await service.collection_facts(db, [profile_id]))[profile_id]
    assert {row["obligation_id"] for row in facts} == {str(first), str(second)} and len(facts) == 2


async def test_agreement_supersession_keeps_original_earned_beneficiary_and_rate(db):
    setup = await compensated_file(db, require_collection=False)
    ack = await service.reconcile(db, setup.desk, setup.row.id, Reconcile(idempotency_key=uuid4(), reason="Original earned agreement"))
    newer = await service.approve_agreement(db, setup.desk, AgreementCreate(company_id=setup.company.id, program_key="test_program",
        signed_document_file_id=setup.pdf.id, expected_content_hash=setup.pdf.content_hash, signed_on=service.today(),
        effective_from=service.today() + timedelta(days=1), method="percent", basis="funded_principal", value=50,
        require_qc_collected=False, signed_agreement_reviewed=True, eligibility_confirmed=True, reason="New terms for future unearned files"))
    result = await service.earnings(db, setup.owner)
    assert result["items"][0]["agreement_id"] == setup.agreement["id"] != newer["id"]
    assert result["items"][0]["value"] == 1 and result["items"][0]["earned_cents"] == 100000
    assert result["items"][0]["id"] == ack["payable_id"] and result["items"][0]["beneficiary_company_id"] == setup.company.id


@pytest.mark.parametrize("funded", [True, False])
async def test_future_agreement_preserves_current_projection_and_late_prior_funding(db, monkeypatch, funded):
    setup = await compensated_file(db, require_collection=False)
    original_day = service.today()
    newer = await service.approve_agreement(db, setup.desk, AgreementCreate(company_id=setup.company.id, program_key="test_program",
        signed_document_file_id=setup.pdf.id, expected_content_hash=setup.pdf.content_hash, signed_on=original_day,
        effective_from=original_day + timedelta(days=1), method="percent", basis="funded_principal", value=2,
        require_qc_collected=False, signed_agreement_reviewed=True, eligibility_confirmed=True, reason="Reviewed future agreement version"))
    if not funded:
        setup.funding.superseded_at = service.now()
        setup.profile.underwriting_status = "approved"
        await db.flush()
    current = (await service.earnings(db, setup.owner))["items"][0]
    assert current["agreement_id"] == setup.agreement["id"] and current["projected_cents"] == 100000
    monkeypatch.setattr(service, "today", lambda: original_day + timedelta(days=2))
    later = (await service.earnings(db, setup.owner))["items"][0]
    assert later["agreement_id"] == (setup.agreement["id"] if funded else newer["id"])
    assert later["projected_cents"] == (100000 if funded else 200000)
    if funded:
        ack = await service.reconcile(db, setup.desk, setup.row.id,
            Reconcile(idempotency_key=uuid4(), reason="Late reconciliation preserves funding-date agreement"))
        assert ack["earned_cents"] == 100000


async def test_agreement_version_cannot_retroactively_replace_existing_start_date(db):
    setup = await compensated_file(db, require_collection=False)
    with pytest.raises(HTTPException, match="409"):
        await service.approve_agreement(db, setup.desk, AgreementCreate(company_id=setup.company.id, program_key="test_program",
            signed_document_file_id=setup.pdf.id, expected_content_hash=setup.pdf.content_hash, signed_on=service.today(),
            effective_from=service.today(), method="percent", basis="funded_principal", value=99,
            require_qc_collected=False, signed_agreement_reviewed=True, eligibility_confirmed=True, reason="Cannot retroactively rewrite agreed window"))
    assert (await service.earnings(db, setup.owner))["items"][0]["value"] == 1


async def test_same_firm_reassignment_sync_never_rewrites_referral_origin(db):
    company, other_company = await firm(db, "Same firm"), await firm(db, "Other firm")
    original, next_owner, outsider = await person(db, company), await person(db, company), await person(db, other_company)
    desk = await person(db, role=Role.SUPER_ADMIN)
    row = await lead(db, original)
    link = await service.register_created_file(db, row, original)
    row.broker_id = next_owner.id
    await service.sync_assignment(db, row, desk)
    assert link.origin_user_id == original.id and link.assigned_user_id == next_owner.id
    row.broker_id = outsider.id
    with pytest.raises(HTTPException):
        await service.sync_assignment(db, row, desk)


async def test_contact_correction_revokes_authority_and_never_rebinds_client_account(db, monkeypatch):
    setup = await compensated_file(db)
    invalidate = AsyncMock()
    monkeypatch.setattr("app.services.partner_client_authority.invalidate_for_contact_change", invalidate)
    await service.patch_lead(db, setup.owner, setup.row.id, LeadPatch(expected_version=1,
        phone="9735550148", contact_name="Corrected client name", reason="Corrected the provided client contacts"))
    assert setup.row.phone == "+19735550148" and setup.row.full_name == "Corrected client name"
    invalidate.assert_awaited_once()
    assert setup.profile.client_id is None


async def test_invitation_is_explicit_and_does_not_reuse_another_company_account(db, monkeypatch):
    company = await firm(db, "Invite firm")
    admin = await person(db, company, admin=True)
    invite = AsyncMock()
    monkeypatch.setattr("app.services.clerk.invite_user", invite)
    result = await service.invite_member(db, admin,
        MemberInvite(name="New colleague", email="new-colleague@example.com", send_invitation=True))
    assert result["active"] and not result["is_admin"]
    invite.assert_awaited_once()
    with pytest.raises(HTTPException):
        await service.invite_member(db, admin, MemberInvite(name="Existing colleague", email="new-colleague@example.com", send_invitation=True))
    assert invite.await_count == 1


async def test_valid_compensation_mutations_are_staff_only(db):
    setup = await compensated_file(db)
    valid_agreement = {"company_id": str(setup.company.id), "program_key": "test_program",
        "signed_document_file_id": str(setup.pdf.id), "expected_content_hash": setup.pdf.content_hash,
        "signed_on": service.today().isoformat(), "effective_from": service.today().isoformat(),
        "method": "percent", "basis": "funded_principal", "value": 50, "eligibility_confirmed": True,
        "signed_agreement_reviewed": True, "reason": "Partner cannot approve own income"}
    async with client(db, setup.owner) as api:
        assert (await api.post("/partner-workspace/agreements", json=valid_agreement)).status_code == 403
        assert (await api.post(f"/partner-workspace/earnings/{setup.row.id}/reconcile",
            json={"idempotency_key": str(uuid4()), "reason": "Partner cannot accrue own income"})).status_code == 403
        assert (await api.get(f"/partner-workspace/earnings/{setup.row.id}/collection-evidence")).status_code == 403
