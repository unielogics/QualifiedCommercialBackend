"""Exact origination-only economics and consent-bound, isolated local referrals."""
from datetime import date, timedelta
from decimal import Decimal
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI, HTTPException
from pydantic import ValidationError
from sqlalchemy import func, select

from app.db import get_db
from app.deps import get_current_user
from app.models.bucket import BucketFile
from app.models.partner_workspace import (
    PartnerCompensationAgreement,
    PartnerLedgerEntry,
    PartnerPayable,
)
from app.models.tax_partner_network import TaxPartnerClosingEvidence, TaxPartnerReferralCase
from app.routers.tax_partner_network import public_router, router
from app.schemas.partner_workspace import (
    AgreementCreate,
    FileCompensationWrite,
    Reconcile,
    Settlement,
)
from app.schemas.tax_partner_network import (
    ClosingEvidenceCreate,
    OfferVersionCreate,
    ReferralCaseAction,
    ReferralCaseCreate,
    ReferralDecision,
    ReferralOutcome,
    ReferralProfilePatch,
    ReferralProfileReview,
)
from app.services import partner_file_compensation as pricing
from app.services import partner_workspace as workspace
from app.services import tax_partner_network as network
from app.services import tax_partner_offers as offers
from app.services.us_banking_calendar import add_banking_days, is_banking_day
from app.tests.test_partner_workspace import compensated_file, firm, person
from app.tests.test_partner_workspace import db as db
from app.tests.test_partner_workspace import template_database as template_database


def preferences(**changes):
    return ReferralProfilePatch(expected_version=0, opted_in=True, service_states=["NY"], service_cities=["Albany"],
        service_zips=["12207"], specialties=["business_tax", "tax_transcripts"],
        credentials=[{"kind": "cpa", "identifier": "Synthetic license", "state": "NY"}], availability="available",
        professional_status_confirmed=True, compensation_rules_confirmed=True, independent_engagement_confirmed=True,
        reason="Firm explicitly opts in after reviewing professional obligations", **changes)


async def approve_firm(db, setup, company=None, owner=None):
    company, owner = company or setup.company, owner or setup.owner
    read = await network.save_profile(db, owner, preferences())
    return await network.review_profile(db, setup.desk, ReferralProfileReview(company_id=company.id,
        expected_version=read["version"], decision="approved", compensation_eligible=True,
        reason="Reviewed current professional/jurisdiction compensation eligibility separately from generic firm agreement"))


async def campaign(db, monkeypatch, *, approved=True):
    setup = await compensated_file(db, require_collection=False)
    agreement = await db.get(PartnerCompensationAgreement, setup.agreement["id"])
    agreement.method, agreement.basis, agreement.value = "ratio", "qc_origination_fee", Decimal(0)
    agreement.campaign_key, agreement.share_numerator, agreement.share_denominator = offers.CAMPAIGN, 1, 3
    # The actual signed origination charge differs from the current working forecast.
    setup.obligation.origination_fee_cents = 480000
    setup.obligation.consulting_fee_cents = 90000
    setup.obligation.gross_fee_cents = 570000
    setup.obligation.bank_direct_cents = 570000
    setup.obligation.status = "prepared"  # Intentionally uncollected: campaign does not wait for QC collection.
    proof = BucketFile(bucket_id=setup.row.bucket_id, file_name="Executed client origination charge.pdf",
        s3_key="synthetic/signed-client.pdf", content_hash="b" * 64, content_type="application/pdf", status="uploaded", size_bytes=100)
    db.add(proof)
    await db.flush()
    setup.obligation.agreement_document_id, setup.obligation.agreement_sha256 = proof.id, proof.content_hash
    setup.source_pdf = proof
    setup.funding.actual_funding_date = workspace.today()
    setup.closing_on = workspace.today() - timedelta(days=7)
    agreement.effective_from = setup.closing_on
    async def consent(*args, **kwargs):
        return {"eligible": approved, "status": "approved" if approved else "purpose_not_authorized", "source_id": "synthetic-consent",
            "version": 1, "review_revision": 1, "jurisdictions": ["NY"], "evidence_refs": ["signed-purpose-proof"]}
    monkeypatch.setattr("app.services.tax_partner_applications.consent_eligibility", consent)
    await approve_firm(db, setup)
    await db.flush()
    body = ClosingEvidenceCreate(funding_confirmation_id=setup.funding.id, expected_funding_version=setup.funding.version,
        fee_obligation_id=setup.obligation.id, expected_obligation_version=setup.obligation.record_version,
        verified_closing_on=setup.closing_on, evidence_file_id=proof.id, expected_content_hash=proof.content_hash,
        signed_origination_charge_reviewed=True, verified_closing_reviewed=True, idempotency_key=uuid4(),
        reason="Reviewed exact signed origination fee and verified closing event for this funding")
    await offers.review_closing(db, setup.desk, setup.row.id, body)
    return setup


@pytest.mark.parametrize("amount,numerator,denominator,expected", [
    (4800, 1, 3, 160000), (4000, 1, 3, 133333), ("0.01", 1, 3, 0), ("0.02", 1, 3, 1),
    (6500, 1, 3, 216667), (0, 1, 3, 0), (123, 0, 3, 0), (None, 1, 3, None),
    ("NaN", 1, 3, None), (100, 4, 3, None), (100, 1, 0, None),
    ("not money", 1, 3, None), (100, True, 3, None),
])
def test_rational_share_rounds_only_final_cents(amount, numerator, denominator, expected):
    assert offers.ratio_cents(amount, numerator, denominator) == expected


def test_federal_reserve_calendar_saturday_friday_open_sunday_monday_closed_and_year_boundary():
    assert is_banking_day(date(2027, 6, 18))  # Juneteenth Saturday: Friday remains open.
    assert is_banking_day(date(2027, 12, 24))  # Christmas Saturday.
    assert not is_banking_day(date(2027, 7, 5))
    assert add_banking_days(date(2027, 7, 2)) == date(2027, 7, 8)
    assert add_banking_days(date(2027, 12, 23)) == date(2027, 12, 28)
    assert add_banking_days(date(2026, 12, 30)) == date(2027, 1, 5)
    assert add_banking_days(date(2027, 11, 24)) == date(2027, 11, 30)


async def test_campaign_uses_actual_origination_only_uncollected_and_records_exact_share(db, monkeypatch):
    setup = await campaign(db, monkeypatch)
    view = await pricing.read(db, setup.desk, setup.row.id)
    assert view["method"] == "ratio" and view["share_numerator"] == 1 and view["share_denominator"] == 3
    assert view["projected_cents"] == 133333  # Working origination4000 /3, consulting excluded.
    assert view["amendment_target_cents"] == 160000  # Actual agreed origination4800 /3.
    assert view["earning_eligible"] and not view["require_qc_collected"]
    candidates = await offers.closing_candidates(db, setup.desk, setup.row.id)
    assert candidates["obligations"][0]["status"] == "prepared"
    assert candidates["obligations"][0]["origination_cents"] == 480000
    assert candidates["obligations"][0]["signed_document_file_id"] == setup.source_pdf.id
    result = await workspace.reconcile(db, setup.desk, setup.row.id, Reconcile(idempotency_key=uuid4(), reason="Verified campaign eligibility and exact closed fee source"))
    assert result["earned_cents"] == 160000
    payable = await db.get(PartnerPayable, result["payable_id"])
    assert payable.basis_snapshot["funding_cycle"]["campaign_source"]["origination_fee_cents"] == 480000
    queue = await offers.payout_queue(db, setup.desk, status="due")
    assert queue["total"] == 1 and queue["items"][0]["payout"]["due_on"] == add_banking_days(setup.closing_on)
    assert queue["items"][0]["earned_origination_basis_cents"] == 480000
    assert not any(key.startswith("_") for key in queue["items"][0])


async def test_campaign_requires_specific_client_and_firm_eligibility_and_exact_closing(db, monkeypatch):
    setup = await campaign(db, monkeypatch, approved=False)
    current = await pricing.read(db, setup.desk, setup.row.id)
    assert current["projected_cents"] == 133333 and not current["earning_eligible"]
    assert "client_jurisdiction_disclosure_review_required" in current["payout"]["hold_reasons"]
    with pytest.raises(HTTPException):
        await workspace.reconcile(db, setup.desk, setup.row.id, Reconcile(idempotency_key=uuid4(), reason="No permission cannot accrue"))
    assert await db.scalar(select(func.count()).select_from(PartnerLedgerEntry)) == 0


async def test_closed_source_replacement_cannot_rewrite_old_entitlement(db, monkeypatch):
    setup = await campaign(db, monkeypatch)
    result = await workspace.reconcile(db, setup.desk, setup.row.id, Reconcile(idempotency_key=uuid4(), reason="Verified original exact campaign source"))
    payable = await db.get(PartnerPayable, result["payable_id"])
    baseline = dict(payable.basis_snapshot)
    setup.source_pdf.content_hash = "c" * 64
    await db.flush()
    current = await pricing.read(db, setup.desk, setup.row.id)
    assert current["requires_review"] and not current["earning_eligible"]
    assert current["earned_cents"] == 160000 and payable.basis_snapshot == baseline
    with pytest.raises(HTTPException):
        await workspace.settlement(db, setup.desk, payable.id, Settlement(expected_version=payable.record_version,
            idempotency_key=uuid4(), kind="payment", amount_cents=160000, occurred_on=workspace.today(),
            reference="Synthetic external payment", reason="Changed proof must hold settlement"))


async def test_file_ratio_exception_reuses_explicit_amendment_and_paid_floor(db, monkeypatch):
    setup = await campaign(db, monkeypatch)
    result = await workspace.reconcile(db, setup.desk, setup.row.id, Reconcile(idempotency_key=uuid4(), reason="Verified initial exact campaign entitlement"))
    current = await pricing.read(db, setup.desk, setup.row.id)
    saved = await pricing.write(db, setup.desk, setup.row.id, FileCompensationWrite(expected_version=current["expected_version"],
        expected_context=current["expected_context"], idempotency_key=uuid4(), mode="file_override", program_key="test_program",
        method="ratio", basis="qc_origination_fee", value=0, share_numerator=1, share_denominator=2, require_qc_collected=False,
        reason="Explicit staff-reviewed file-specific rational share exception"))
    assert saved["requires_amendment"] and saved["earned_cents"] == 160000 and saved["amendment_delta_cents"] == 80000
    with pytest.raises(HTTPException):
        await workspace.reconcile(db, setup.desk, setup.row.id, Reconcile(idempotency_key=uuid4(), reason="Ordinary reconcile cannot silently apply rate change"))
    applied = await workspace.reconcile(db, setup.desk, setup.row.id, Reconcile(idempotency_key=uuid4(), reason="Explicitly apply reviewed file share amendment",
        apply_current_terms=True, expected_terms_version=saved["expected_version"], expected_terms_context=saved["expected_context"]))
    assert applied["earned_cents"] == 240000
    entries = (await db.scalars(select(PartnerLedgerEntry).where(PartnerLedgerEntry.payable_id == result["payable_id"])) ).all()
    assert [row.amount_cents for row in entries if row.kind == "earned"] == [160000, 80000]


async def test_referral_is_explicit_opt_in_client_permission_before_intro_no_ownership_or_docs(db, monkeypatch):
    setup = await campaign(db, monkeypatch)
    target = await firm(db, "Synthetic target firm")
    admin = await person(db, target, admin=True)
    outsider = await person(db, await firm(db, "Other target firm"), admin=True)
    await approve_firm(db, setup, target, admin)
    allowed = False
    async def consent(*args, **kwargs):
        assert kwargs["recipient_company_id"] == target.id
        return {"eligible": allowed, "status": "approved" if allowed else "recipient_not_authorized", "source_id": "specific-proof", "version": 1}
    monkeypatch.setattr("app.services.tax_partner_applications.consent_eligibility", consent)
    request = ReferralCaseCreate(intake_id=setup.row.id, target_company_id=target.id,
        reason_kind="transcript_discrepancy", summary="Client requested help resolving a genuine transcript discrepancy",
        service_state="NY", idempotency_key=uuid4())
    draft = await network.create_case(db, setup.desk, request)
    assert (await network.create_case(db, setup.desk, request))["deduplicated"]
    assert (await network.cases(db, admin))["total"] == 0
    offer = ReferralCaseAction(expected_version=1, idempotency_key=uuid4(), reason="Staff reviewed specific client introduction permission")
    with pytest.raises(HTTPException):
        await network.case_action(db, setup.desk, draft["id"], offer, "offer")
    allowed = True
    introduced = await network.case_action(db, setup.desk, draft["id"], offer, "offer")
    assert introduced["status"] == "offered"
    incoming = (await network.cases(db, admin))["items"][0]
    assert incoming["intake_id"] is None and incoming["client_contact"]["email"] == setup.row.email
    assert (await network.cases(db, outsider))["total"] == 0
    accepted = await network.case_action(db, admin, draft["id"], ReferralDecision(expected_version=2,
        idempotency_key=uuid4(), decision="accepted", reason="Firm explicitly accepts this independent tax-service introduction"), "decision")
    assert accepted["status"] == "accepted"
    allowed = False
    revoked = (await network.cases(db, admin))["items"][0]
    assert revoked["client_contact"] is None and revoked["summary"] == "Client permission requires review"
    outcome = await network.case_action(db, admin, draft["id"], ReferralOutcome(expected_version=3, idempotency_key=uuid4(),
        outcome="client_declined", reason="Client withdrew permission and declined independent services"), "outcome")
    assert outcome["status"] == "completed"
    assert setup.row.referral_partner_company_id == setup.company.id  # No cross-firm ownership transfer.
    assert await db.scalar(select(func.count()).select_from(TaxPartnerReferralCase)) == 1


async def test_profile_review_and_foreign_firm_guards(db):
    setup = await compensated_file(db, require_collection=False)
    initial = await network.read_profile(db, setup.owner)
    assert initial["version"] == 0 and not initial["compensation_eligible"]
    await approve_firm(db, setup)
    approved = await network.read_profile(db, setup.owner)
    assert approved["compensation_eligible"] and approved["review_status"] == "approved"
    member = await person(db, setup.company)
    with pytest.raises(HTTPException):
        await network.save_profile(db, member, preferences())
    foreign = await person(db, await firm(db, "Foreign firm"), admin=True)
    with pytest.raises(HTTPException):
        await network.read_profile(db, foreign, setup.company.id)
    assert (await network.directory(db, setup.desk, state="NY", specialty="tax_transcripts"))["total"] == 1
    assert (await network.directory(db, setup.desk, state="CA"))["total"] == 0


async def test_referral_permission_uses_legacy_actual_owner_firm_without_creating_new_ownership(db, monkeypatch):
    from app.tests.test_partner_workspace import lead
    company = await firm(db, "Legacy source firm")
    owner = await person(db, company)
    intake = await lead(db, owner)
    intake.referral_partner_company_id = None
    await db.flush()
    target = await firm(db, "Different recipient firm")
    async def permission(*args, **kwargs):
        assert kwargs["company_id"] == company.id
        assert kwargs["recipient_company_id"] == target.id
        return {"eligible": True, "status": "approved"}
    monkeypatch.setattr("app.services.tax_partner_applications.consent_eligibility", permission)
    result = await network._permission(db, NS(intake_id=intake.id, target_company_id=target.id))
    assert result["eligible"] and intake.referral_partner_company_id is None
    assert await db.get(workspace.PartnerFileLink, intake.id) is None


async def test_eligibility_review_survives_availability_but_not_jurisdiction_or_credentials(db):
    setup = await compensated_file(db, require_collection=False)
    approved = await approve_firm(db, setup)
    change = preferences().model_copy(update={"expected_version": approved["version"], "availability": "unavailable", "opted_in": False})
    unavailable = await network.save_profile(db, setup.owner, change)
    assert unavailable["review_status"] == "pending" and unavailable["compensation_eligible"]
    changed_state = await network.save_profile(db, setup.owner, change.model_copy(update={
        "expected_version": unavailable["version"], "service_states": ["CA"]}))
    assert not changed_state["compensation_eligible"] and changed_state["compensation_review_status"] == "requires_review"


def test_ratio_schema_rejects_rounded_percentage_and_invalid_collection_or_share():
    base = dict(company_id=uuid4(), program_key="program", signed_document_file_id=uuid4(), expected_content_hash="a" * 64,
        signed_on=date.today(), effective_from=date.today(), method="ratio", basis="qc_origination_fee", value=0,
        campaign_key=offers.CAMPAIGN, share_numerator=1, share_denominator=3, require_qc_collected=False,
        eligibility_confirmed=True, signed_agreement_reviewed=True, reason="Specific reviewed campaign signed agreement")
    assert AgreementCreate(**base).share_denominator == 3
    for invalid in ({"value": "33.3333"}, {"share_denominator": 0}, {"share_numerator": 4}, {"require_qc_collected": True}, {"campaign_key": None}):
        with pytest.raises(ValidationError):
            AgreementCreate(**{**base, **invalid})


def test_payout_uses_verified_closing_not_estimate_and_late_funding_is_immediately_due():
    facts = {"holds": [], "closing_on": date(2027, 7, 2)}
    pending = offers.payout_state(campaign=offers.CAMPAIGN, facts=facts, earned=160000, paid=0, as_of=date(2027, 7, 7))
    assert pending["status"] == "scheduled" and pending["due_on"] == date(2027, 7, 8)
    assert offers.payout_state(campaign=offers.CAMPAIGN, facts=facts, earned=160000, paid=0, as_of=date(2027, 7, 12))["status"] == "due"
    assert offers.payout_state(campaign=offers.CAMPAIGN, facts={"holds": ["verified_funding_required"], "closing_on": None}, earned=0, paid=0)["due_on"] is None


def test_frozen_closed_source_excludes_consulting_and_requires_exact_funding():
    funding = NS(id=uuid4())
    identity = ("application_term_sheet", uuid4(), 3)
    row = {"id": str(uuid4()), "category": "origination", "label": "QC origination", "payer": "borrower", "recipient_role": "platform",
        "timing": "closing", "method": "percent", "value": 4, "basis": "loan_amount", "enabled": True, "applicability": "all"}
    sheet = NS(deal_budget_snapshot={"revision": 7, "currency": "USD", "rows": [row, {**row, "id": str(uuid4()), "category": "consulting", "method": "fixed", "value": 9999}]})
    facility = NS(id=uuid4(), term_kind=identity[0], term_sheet_id=identity[1], term_sheet_version=3,
        status="closed", closed_at=workspace.now(), closing_date=date(2027, 1, 1), refinanced_by_id=None,
        funding_confirmation_id=funding.id, revision=4, terms={"amount": 120000})
    assert offers.frozen_facility_source(NS(sheets={identity: sheet}), funding, facility)["amount"] == 4800
    facility.funding_confirmation_id = uuid4()
    assert offers.frozen_facility_source(NS(sheets={identity: sheet}), funding, facility) is None
    facility.funding_confirmation_id = funding.id
    row["enabled"] = False
    assert offers.frozen_facility_source(NS(sheets={identity: sheet}), funding, facility)["amount"] == 0


async def test_public_config_exact_business_allowlist_published_ranges_unknowns_and_no_private_data(db, monkeypatch):
    terms = NS(qc_fee_default_percent=4, qc_fee_cap_percent=4, minimum_amount=50000, maximum_amount=250000,
        minimum_term_months=24, maximum_term_months=24, version=2)
    data = [NS(program_key=offers.BUSINESS_PROGRAMS[0], name="Quidity 2 Yrs Working Capital", commercial_terms=terms),
        NS(program_key="equipment_financing", name="Equipment financing", commercial_terms=None),
        NS(program_key="private_funding", name="MUST NOT BE PUBLIC", commercial_terms=terms),
        NS(program_key="dscr", name="Real estate product outside this campaign", commercial_terms=terms)]
    monkeypatch.setattr("app.services.public_funding_programs.public_catalog", AsyncMock(return_value=data))
    app = FastAPI()
    app.include_router(public_router)
    app.dependency_overrides[get_db] = lambda: db
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as http:
        response = await http.get("/public/partner-offers/tax-season-2027")
    assert response.status_code == 200
    result = response.json()
    assert result["schema_version"] == 2
    assert result["programs"][0]["sample_financing_amount"] == 120000
    assert result["programs"][0]["sample_partner_earnings_cents"] == 160000
    assert result["programs"][0]["earnings_model"] == {"kind": "proportional", "partner_cents_numerator": "1", "financing_cents_denominator": "75", "rounding": "half_up"}
    assert result["payout"] == {"business_days": 3, "anchor": "verified_closing", "requires_verified_funding": True}
    assert result["programs"][0]["min_amount"] == 50000 and result["programs"][0]["max_term_months"] == 24
    assert result["programs"][1]["earnings_model"] is None and result["programs"][1]["sample_partner_earnings_cents"] is None
    assert {item["program_key"] for item in result["programs"]} == {offers.BUSINESS_PROGRAMS[0], "equipment_financing"}
    assert "MUST NOT" not in response.text and "financial_limits" not in response.text
    for forbidden in ("\"share\"", "share_numerator", "share_denominator", "qc_origination_fee", "default_fee_percent", "fee_cap_percent", "qc_fee", "origination_amount", "consulting"):
        assert forbidden not in response.text
    assert not db.new and not db.dirty


async def test_template_changes_version_future_offer_does_not_reprice_signed_agreements(db, monkeypatch):
    setup = await campaign(db, monkeypatch)
    monkeypatch.setattr("app.services.public_funding_programs.public_catalog", AsyncMock(return_value=[]))
    request = OfferVersionCreate(expected_version=1, idempotency_key=uuid4(),
        share_numerator=1, share_denominator=2, effective_from=workspace.today() + timedelta(days=1),
        reason="New explicitly reviewed future commercial campaign template")
    result = await offers.create_offer_version(db, setup.desk, request)
    assert result["version"] == 2
    assert (await offers.create_offer_version(db, setup.desk, request))["deduplicated"]
    assert (await offers.public_offer(db))["version"] == "2027.1"
    agreement = await db.get(PartnerCompensationAgreement, setup.agreement["id"])
    assert agreement.share_denominator == 3
    with pytest.raises(HTTPException):
        await offers.create_offer_version(db, setup.owner, OfferVersionCreate(expected_version=2, idempotency_key=uuid4(), share_numerator=1,
            share_denominator=2, effective_from=workspace.today() + timedelta(days=2), reason="Partner cannot publish their own payable rate"))


@pytest.mark.parametrize("rate,cap,expected", [
    (4, None, ("1", "75", 160000)), (4, 4, ("1", "75", 160000)),
    (6, 4, ("1", "75", 160000)), (0, None, ("0", "1", 0)),
    (None, 4, None), ("NaN", None, None), (4, "NaN", None), (-1, None, None),
])
def test_public_partner_only_model_exact_cents_unknowns_caps_and_zero(rate, cap, expected):
    terms = NS(qc_fee_default_percent=rate, qc_fee_cap_percent=cap)
    model = offers.public_earnings_model(terms, 1, 3)
    if expected is None:
        assert model is None
        assert offers.illustrative_partner_cents(Decimal(120000), model) is None
    else:
        numerator, denominator, sample = expected
        assert (model["partner_cents_numerator"], model["financing_cents_denominator"]) == (numerator, denominator)
        assert offers.illustrative_partner_cents(Decimal(120000), model) == sample
        assert set(model) == {"kind", "partner_cents_numerator", "financing_cents_denominator", "rounding"}


def test_public_model_fractional_cents_clamped_samples_and_private_payable_math_unchanged():
    model = offers.public_earnings_model(NS(qc_fee_default_percent=4, qc_fee_cap_percent=4), 1, 3)
    assert offers.illustrative_partner_cents(Decimal("0.37"), model) == 0
    assert offers.illustrative_partner_cents(Decimal("0.38"), model) == 1
    assert offers.sample_financing_amount(NS(minimum_amount=150000, maximum_amount=15000000)) == 150000
    assert offers.sample_financing_amount(NS(minimum_amount=5000, maximum_amount=50000)) == 50000
    assert offers.sample_financing_amount(None) == 120000
    agreement = NS(method="ratio", value=0, basis="qc_origination_fee", share_numerator=1, share_denominator=3)
    assert workspace.compensation_cents(agreement, origination=Decimal("4800.01")) == 160000
    assert workspace.compensation_cents(agreement, origination=Decimal("4800.02")) == 160001


async def test_public_response_allowlist_strips_accidentally_added_private_fields(db, monkeypatch):
    payload = {"schema_version": 2, "campaign_key": offers.CAMPAIGN, "version": "2027.1",
        "payout": {"business_days": 3, "anchor": "verified_closing", "requires_verified_funding": True},
        "defaults": {"funded_share_percent": 30, "financing_amount": 120000, "program_key": offers.BUSINESS_PROGRAMS[0]},
        "share": {"numerator": 1, "denominator": 3}, "qc_fee_amount": 4800,
        "programs": [{"program_key": offers.BUSINESS_PROGRAMS[0], "name": "Public business program", "min_amount": 50000,
            "max_amount": 250000, "min_term_months": 24, "max_term_months": 24, "published_version": 2,
            "sample_financing_amount": 120000, "sample_partner_earnings_cents": 160000,
            "earnings_model": {"kind": "proportional", "partner_cents_numerator": "1", "financing_cents_denominator": "75", "rounding": "half_up"},
            "default_fee_percent": 4, "fee_cap_percent": 4, "internal_rules": {"private": True}}]}
    monkeypatch.setattr(offers, "public_offer", AsyncMock(return_value=payload))
    app = FastAPI()
    app.include_router(public_router)
    app.dependency_overrides[get_db] = lambda: db
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as http:
        result = await http.get("/public/partner-offers/tax-season-2027")
    assert result.status_code == 200
    assert set(result.json()) == {"schema_version", "campaign_key", "version", "payout", "defaults", "programs"}
    for forbidden in ("\"share\"", "qc_fee_amount", "default_fee_percent", "fee_cap_percent", "internal_rules"):
        assert forbidden not in result.text


async def test_due_alerts_in_app_only_deduplicated_and_payout_filter_before_page(db, monkeypatch):
    from app.models.notification import Notification
    setup = await campaign(db, monkeypatch)
    await workspace.reconcile(db, setup.desk, setup.row.id, Reconcile(idempotency_key=uuid4(), reason="Record eligible tax campaign fee"))
    assert await offers.due_alerts(db) == 1
    await db.flush()
    assert await offers.due_alerts(db) == 0
    row = await db.scalar(select(Notification).where(Notification.event_type == "partner.payout_due"))
    assert row.channels == ["in_app"] and row.emailed_at is None and row.pushed_at is None
    assert (await offers.payout_queue(db, setup.desk, status="held", offset=0, limit=1))["total"] == 0
    assert (await offers.payout_queue(db, setup.desk, status="due", offset=1, limit=1))["total"] == 1
    with pytest.raises(HTTPException):
        await offers.payout_queue(db, setup.owner)


async def test_scheduler_records_eligible_initial_earnings_and_due_alert_without_manual_reconcile(db, monkeypatch):
    from app.models.notification import Notification
    setup = await campaign(db, monkeypatch)
    assert (await pricing.read(db, setup.desk, setup.row.id))["payout"]["status"] == "held"
    assert await offers.due_alerts(db) == 1
    recorded = await pricing.read(db, setup.desk, setup.row.id)
    assert recorded["earned_cents"] == 160000 and recorded["payout"]["status"] == "due"
    assert await offers.due_alerts(db) == 0
    entries = (await db.scalars(select(PartnerLedgerEntry).where(PartnerLedgerEntry.kind == "earned"))).all()
    assert len(entries) == 1 and entries[0].amount_cents == 160000 and entries[0].created_by_user_id is None
    assert await db.scalar(select(func.count()).select_from(Notification).where(Notification.event_type == "partner.payout_due")) == 1


async def test_automatic_campaign_drain_holds_missing_permission_and_never_changes_legacy_or_earned_terms(db, monkeypatch):
    await campaign(db, monkeypatch, approved=False)
    assert await offers.accrue_verified_campaign(db, limit=1) == 0
    assert await db.scalar(select(func.count()).select_from(PartnerLedgerEntry)) == 0
    # No legacy firm/file enters the campaign merely because the scheduler runs.
    legacy = await compensated_file(db, require_collection=False)
    assert await offers.accrue_verified_campaign(db) == 0
    assert (await pricing.read(db, legacy.desk, legacy.row.id))["earned_cents"] == 0


async def test_automatic_initial_accrual_does_not_replenish_reversal_or_apply_changed_working_terms(db, monkeypatch):
    setup = await campaign(db, monkeypatch)
    assert await offers.accrue_verified_campaign(db) == 1
    current = await pricing.read(db, setup.desk, setup.row.id)
    values = await workspace.earnings(db, setup.desk, intake_id=setup.row.id)
    payable_id = values["items"][0]["id"]
    await workspace.settlement(db, setup.desk, payable_id, Settlement(expected_version=values["items"][0]["expected_version"],
        idempotency_key=uuid4(), kind="earning_reversal", amount_cents=10000, occurred_on=workspace.today(),
        reference="Synthetic reviewed correction", reason="Staff explicitly records an actual earnings correction"))
    assert await offers.accrue_verified_campaign(db) == 0
    assert (await pricing.read(db, setup.desk, setup.row.id))["earned_cents"] == 150000
    current = await pricing.read(db, setup.desk, setup.row.id)
    await pricing.write(db, setup.desk, setup.row.id, FileCompensationWrite(expected_version=current["expected_version"],
        expected_context=current["expected_context"], idempotency_key=uuid4(), mode="file_override", program_key="test_program",
        method="ratio", basis="qc_origination_fee", value=0, share_numerator=1, share_denominator=2, require_qc_collected=False,
        reason="Staff changes future working pricing without applying an earnings amendment"))
    assert await offers.accrue_verified_campaign(db) == 0
    assert (await pricing.read(db, setup.desk, setup.row.id))["earned_cents"] == 150000


async def test_closing_evidence_rejects_wrong_profile_stale_version_and_future_date(db, monkeypatch):
    setup = await campaign(db, monkeypatch)
    before = await db.scalar(select(func.count()).select_from(TaxPartnerClosingEvidence))
    body = dict(funding_confirmation_id=setup.funding.id, expected_funding_version=setup.funding.version,
        fee_obligation_id=setup.obligation.id, expected_obligation_version=setup.obligation.record_version,
        verified_closing_on=workspace.today(), evidence_file_id=setup.source_pdf.id, expected_content_hash=setup.source_pdf.content_hash,
        signed_origination_charge_reviewed=True, verified_closing_reviewed=True,
        reason="Review exact verified closing and agreed origination evidence")
    for invalid in ({"expected_funding_version": 999}, {"expected_obligation_version": 999},
            {"evidence_file_id": setup.pdf.id}, {"verified_closing_on": workspace.today() + timedelta(days=1)}):
        with pytest.raises(HTTPException):
            await offers.review_closing(db, setup.desk, setup.row.id, ClosingEvidenceCreate(**{**body, **invalid}, idempotency_key=uuid4()))
    with pytest.raises(HTTPException):
        await offers.review_closing(db, setup.owner, setup.row.id, ClosingEvidenceCreate(**body, idempotency_key=uuid4()))
    setup.obligation.agreement_document_id = None
    await db.flush()
    with pytest.raises(HTTPException):
        await offers.review_closing(db, setup.desk, setup.row.id, ClosingEvidenceCreate(**body, idempotency_key=uuid4()))
    assert await db.scalar(select(func.count()).select_from(TaxPartnerClosingEvidence)) == before


async def test_partner_cannot_use_staff_queue_template_or_network_routes(db):
    setup = await compensated_file(db, require_collection=False)
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_db] = lambda: db
    app.dependency_overrides[get_current_user] = lambda: setup.owner
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as http:
        for path in ("/partner-workspace/tax-campaign/payouts", "/partner-workspace/referral-network",
                f"/partner-workspace/leads/{setup.row.id}/tax-campaign/closing-evidence"):
            assert (await http.get(path)).status_code == 403
