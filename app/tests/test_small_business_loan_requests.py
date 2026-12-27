from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from fastapi import FastAPI, HTTPException, Response
from httpx import ASGITransport, AsyncClient
from pydantic import ValidationError
from sqlalchemy import func, select, update
from starlette.requests import Request

from app.enums import Role
from app.models.activity import Activity
from app.models.ai_playbook import AIPlaybookTemplate
from app.models.application_profile import ApplicationProfile
from app.models.bucket import Bucket
from app.models.client import Client
from app.models.funding_program import FundingProgramCatalog, FundingProgramCommercialTerms
from app.models.public_underwriting_intake import PublicUnderwritingIntake
from app.routers import dealer_ai_intake
from app.routers import small_business_loans as loans
from app.routers.operator_files import _program_tags_for_intake
from app.services import application_programs, intake_source
from app.tests._sqlite_schema import sqlite_session, sqlite_template
from app.tests.test_quidity_submissions import public_application
from app.tests.test_small_business_catalog_seed import migrate


@pytest.fixture(scope="module")
def database(tmp_path_factory):
    return sqlite_template(tmp_path_factory, "small_business_review_requests")


def form(**fields):
    return loans.LoanReviewRequest.model_validate(
        {
            "program_key": "small_business_fast_working_capital",
            "requested_amount": 250000,
            "full_name": "Avery Reed",
            "business_name": "Example Market",
            "email": "applicant@example.com",
            "phone": "(202) 555-0104",
            "locale": "es",
            "industry_id": "garden-centers",
            "naics_code": "444240",
            "years_in_business": 7,
            "annual_revenue": 500000,
            "monthly_revenue": 41000,
            "average_daily_balance": 12000,
            "email_consent": True,
            "sms_consent": True,
            "idempotency_key": uuid4(),
            **fields,
        }
    )


def fast_capital_capture():
    return public_application(
        loan={
            "amount_requested": 250000,
            "annual_revenue": 500000,
            "purpose": "purchase_inventory",
        }
    )


def request():
    return Request(
        {
            "type": "http",
            "headers": [(b"referer", b"https://qualifiedcommercial.com/es/small-business-loans")],
            "client": ("192.0.2.100", 443),
        }
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("sms", [False, True])
async def test_application_creates_one_reviewable_file_and_never_assigns_an_approval(
    database, tmp_path, monkeypatch, sms
):
    async with sqlite_session(database, tmp_path) as db:
        await db.run_sync(migrate)
        loans._STARTS.clear()
        minimal = form(sms_consent=sms).model_dump(
            exclude={
                "annual_revenue",
                "monthly_revenue",
                "average_daily_balance",
                "years_in_business",
            }
        )
        payload = loans.LoanReviewRequest.model_validate(minimal)
        app = FastAPI()
        app.include_router(loans.router, prefix="/api/v1")
        app.include_router(loans.admin, prefix="/api/v1")
        app.dependency_overrides[loans.get_db] = lambda: db
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            result = await client.post(
                "/api/v1/public/small-business-loans/reviews", json=payload.model_dump(mode="json")
            )
            assert result.status_code == 201 and result.headers["cache-control"] == "no-store"
            receipt = loans.LoanReviewReceipt.model_validate(result.json())
            denied = await client.get(
                f"/api/v1/admin/small-business-loans/reviews/{receipt.reference}"
            )
            assert denied.status_code in {401, 403}
        assert receipt.status == "received" and receipt.screen == "review"
        assert "program_key" not in receipt.model_dump()
        intake = await db.get(PublicUnderwritingIntake, receipt.reference)
        profile = await db.scalar(
            select(ApplicationProfile).where(ApplicationProfile.intake_id == intake.id)
        )
        assert (
            profile.primary_bucket_id == intake.bucket_id and profile.client_id == intake.client_id
        )
        assert profile.naics_code == "444240" and profile.program_selection_mode == "manual"
        assert profile.funding_category == payload.program_key
        assert (
            intake.requested_loan_amount == Decimal("250000")
            and intake.loan_purpose == "Fast Working Capital Loan"
        )
        assert intake_source.source_for_intake(intake)["campaign"] == "small_business_loans"
        assert (
            intake.intake_state["legal_acceptance"]["email"]
            and intake.intake_state["legal_acceptance"]["sms"] is sms
        )
        user = SimpleNamespace(role=Role.SUPER_ADMIN, id=uuid4())
        access = AsyncMock(return_value=profile)
        monkeypatch.setattr(loans.application_profiles, "load_profile", access)
        reviewed = await loans.read_request(intake.id, Response(), db, user)
        access.assert_awaited_once_with(db, profile.id, user)
        assert reviewed["small_business_loan_facts"]["sic_code"] == "5261"
        assert reviewed["small_business_loan_facts"]["naics_code"] == "444240"
        assert "average_daily_balance" not in reviewed["small_business_loan_facts"]
        assert "monthly_revenue" not in reviewed["small_business_loan_facts"]
        snapshot = reviewed["requested_funding_program"]
        assert (snapshot["minimum_term_months"], snapshot["maximum_term_months"]) == (24, 24)
        assert (
            snapshot["amount_status"] == "within_published_range"
            and snapshot["review_mode"] == "staff_review"
        )
        assert snapshot["requested_amount"] == 250000 and snapshot["terms_version"] == 1
        assert not {"legal_acceptance", "small_business_request_hash"} & reviewed.keys()
        await db.execute(
            update(FundingProgramCatalog)
            .where(FundingProgramCatalog.program_key == payload.program_key)
            .values(status="retired")
        )
        await db.commit()
        assert await loans.receive(payload, request(), Response(), db) == receipt
        with pytest.raises(HTTPException, match="changed"):
            await loans.receive(payload.model_copy(update={"sms_consent": not sms}), request(), Response(), db)
        with pytest.raises(HTTPException, match="changed"):
            await loans.receive(
                payload.model_copy(update={"requested_amount": Decimal("99999")}),
                request(),
                Response(),
                db,
            )
        with pytest.raises(HTTPException, match="unavailable"):
            await loans.receive(form(), request(), Response(), db)
        for model in (PublicUnderwritingIntake, Client, Bucket, ApplicationProfile):
            assert await db.scalar(select(func.count()).select_from(model)) == 1


@pytest.mark.asyncio
async def test_range_and_industry_are_reviewed_without_a_credit_decision(
    database, tmp_path, monkeypatch
):
    async with sqlite_session(database, tmp_path) as db:
        await db.run_sync(migrate)
        loans._STARTS.clear()
        payload = form(
            program_key="small_business_secured_mca_refinancing",
            requested_amount=3100000,
            average_daily_balance=0,
            industry_id="other",
            naics_code="541330",
            industry_description="Engineering services",
        )
        receipt = await loans.receive(payload, request(), Response(), db)
        intake = await db.get(PublicUnderwritingIntake, receipt.reference)
        assert intake.intake_state["funding_intent"] == "refinance_debt"
        assert intake.intake_state["small_business_loan_facts"]["average_daily_balance"] == 0
        assert (
            intake.intake_state["requested_funding_program"]["amount_status"]
            == "outside_published_range"
        )
        assert intake.intake_state["requested_funding_program"]["minimum_amount"] is None
        context = {
            "vertical": "main_street",
            "intake_variant": "main_street_v1",
            "intent_kind": "lending",
            "requested_amount": 250000,
            "fact_sources": {},
            "evidence_available": set(),
        }
        monkeypatch.setattr(
            application_programs, "profile_fit_context", AsyncMock(return_value=context)
        )
        candidates = await application_programs.published_candidates(db, SimpleNamespace())
        assert len(candidates) == 4
        assert all(
            row.recommendation_status == "custom_review"
            and row.requires_review
            and not row.eligible
            for row in candidates
        )
        context["requested_amount"] = 3000001
        again = await application_programs.published_candidates(db, SimpleNamespace())
        assert all(
            row.recommendation_status == "custom_review" and not row.eligible for row in again
        )


def test_intake_contract_rejects_unknown_programs_and_invalid_classifications():
    for values in (
        {"program_key": "mca_refinance"},
        {"program_keys": []},
        {"program_keys": ["small_business_ez_term"]},
        {"program_keys": ["small_business_fast_working_capital"] * 2},
        {"program_keys": ["small_business_fast_working_capital", "unknown"]},
        {"requested_amount": "50000.001"},
        {"requested_amount": 0},
        {"sms_consent": "false"},
        {"email_consent": False},
    ):
        with pytest.raises(ValidationError):
            form(**values)
    for values in (
        {"naics_code": "999999"},
        {"sic_code": "1111"},
        {"naics_code": "541330"},
        {"industry_id": "unknown"},
    ):
        with pytest.raises(HTTPException):
            loans._industry(form(**values))


def test_use_of_funds_requires_a_quidity_application_and_valid_choices(monkeypatch):
    monkeypatch.setattr(loans, "get_settings", lambda: SimpleNamespace(quidity_public_enabled=False))
    for program_key in ("small_business_fast_working_capital", "small_business_ez_term"):
        with pytest.raises(ValidationError, match="require an UltraFlex Term Loan application"):
            form(program_key=program_key, use_of_funds=["purchase_inventory"])

    capture = fast_capital_capture()
    for choices, error in (
        ([], "at least 1 item"),
        (["purchase_inventory"] * 2, "Select each use of funds once"),
        (["cash_crunch"], "Choose a primary use of funds"),
        (["purchase_inventory", "unknown_purpose"], "use_of_funds.1"),
    ):
        with pytest.raises(ValidationError, match=error):
            form(quidity_application=capture, quidity_consent=True, use_of_funds=choices)


@pytest.mark.asyncio
async def test_use_of_funds_persists_all_choices_and_only_primary_goes_to_quidity(
    database, tmp_path, monkeypatch
):
    monkeypatch.setattr(loans, "get_settings", lambda: SimpleNamespace(quidity_public_enabled=True))
    encrypt = AsyncMock(return_value=b"synthetic-cipher-test")
    dispatch = AsyncMock()
    monkeypatch.setattr(loans.quidity_submissions, "encrypt", encrypt)
    monkeypatch.setattr(loans.quidity_submissions, "dispatch", dispatch)
    monkeypatch.setattr(loans.quidity_submissions.quidity_client, "environment", lambda: "sandbox")

    async with sqlite_session(database, tmp_path) as db:
        await db.run_sync(migrate)
        loans._STARTS.clear()
        selected = ["marketing_campaign", "purchase_inventory", "cash_crunch"]
        request_body = form(
            quidity_application=fast_capital_capture(),
            quidity_consent=True,
            use_of_funds=selected,
        )
        receipt = await loans.receive(request_body, request(), Response(), db)
        intake = await db.get(PublicUnderwritingIntake, receipt.reference)
        user = SimpleNamespace(role=Role.SUPER_ADMIN, id=uuid4())
        monkeypatch.setattr(loans.application_profiles, "load_profile", AsyncMock())
        staff_view = await loans.read_request(intake.id, Response(), db, user)
        facts = staff_view["small_business_loan_facts"]
        assert facts["use_of_funds"] == selected
        assert facts["primary_use_of_funds"] == "purchase_inventory"

        vendor, readiness = loans.quidity_submissions.vendor_projection(encrypt.await_args.args[2])
        assert readiness["ready"]
        assert vendor["loan"]["purpose"] == "purchase_inventory"
        assert "use_of_funds" not in vendor and "use_of_funds" not in vendor["loan"]
        assert "primary_use_of_funds" not in vendor

        assert await loans.receive(request_body, request(), Response(), db) == receipt
        with pytest.raises(HTTPException, match="changed"):
            await loans.receive(
                request_body.model_copy(update={"use_of_funds": ["marketing_campaign", "purchase_inventory"]}),
                request(),
                Response(),
                db,
            )
        dispatch.assert_awaited_once()


@pytest.mark.asyncio
async def test_multiple_programs_share_one_file_with_independent_versions_and_ranges(
    database, tmp_path
):
    async with sqlite_session(database, tmp_path) as db:
        await db.run_sync(migrate)
        keys = [
            "small_business_fast_working_capital",
            "small_business_jumbo_term",
            "small_business_ez_term",
        ]
        jumbo = await db.scalar(
            select(FundingProgramCatalog.id).where(FundingProgramCatalog.program_key == keys[1])
        )
        await db.execute(
            update(FundingProgramCommercialTerms)
            .where(FundingProgramCommercialTerms.program_id == jumbo)
            .values(version=2)
        )
        await db.execute(
            update(AIPlaybookTemplate)
            .where(AIPlaybookTemplate.funding_program_id == jumbo)
            .values(version=3)
        )
        await db.commit()
        loans._STARTS.clear()
        payload = form(program_keys=keys, requested_amount=300000)
        app = FastAPI()
        app.include_router(loans.router)
        app.dependency_overrides[loans.get_db] = lambda: db
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.post(
                "/public/small-business-loans/reviews", json=payload.model_dump(mode="json")
            )
            assert response.status_code == 201
            receipt = loans.LoanReviewReceipt.model_validate(response.json())
        intake = await db.get(PublicUnderwritingIntake, receipt.reference)
        snapshots = intake.intake_state["requested_funding_programs"]
        assert intake.intake_state["signup_attribution"]["page"] == "/es/small-business-loans/compare"
        assert [item["program_key"] for item in snapshots] == keys
        assert [(item["criteria_version"], item["terms_version"]) for item in snapshots] == [
            (1, 1),
            (3, 2),
            (1, 1),
        ]
        assert [item["amount_status"] for item in snapshots] == [
            "outside_published_range",
            "within_published_range",
            "within_published_range",
        ]
        assert intake.intake_state["requested_funding_program"] == snapshots[0]
        assert snapshots[0]["name"] == "Fast Working Capital Loan"
        assert {"UltraFlex Term Loan", "Jumbo Term Loan", "EZ Term Loan"}.issubset(_program_tags_for_intake(intake))
        lead = dealer_ai_intake._lead_row(
            await dealer_ai_intake._load_admin_dealer_lead(db, intake.id)
        )
        assert lead.requested_program_names == ["UltraFlex Term Loan", "Jumbo Term Loan", "EZ Term Loan"]
        assert (
            lead.requested_program_keys == keys
            and lead.requested_program_name == "UltraFlex Term Loan"
        )
        assert (await db.scalar(select(Activity))).payload["program_keys"] == keys
        assert (await db.scalar(select(Bucket))).ai_context["requested_program_keys"] == keys
        assert (await db.scalar(select(ApplicationProfile))).funding_category == keys[0]
        await db.execute(
            update(FundingProgramCatalog)
            .where(FundingProgramCatalog.id == jumbo)
            .values(status="retired")
        )
        await db.commit()
        assert (
            await loans.receive(payload, request(), Response(), db)
        ).reference == receipt.reference
        with pytest.raises(HTTPException, match="changed"):
            await loans.receive(
                payload.model_copy(update={"program_keys": keys[:1]}), request(), Response(), db
            )
        with pytest.raises(HTTPException) as unavailable:
            await loans.receive(form(program_keys=keys), request(), Response(), db)
        assert unavailable.value.detail == {
            "code": "program_unavailable",
            "program_keys": [keys[1]],
        }
        for model in (PublicUnderwritingIntake, Client, Bucket, ApplicationProfile, Activity):
            assert await db.scalar(select(func.count()).select_from(model)) == 1


@pytest.mark.asyncio
async def test_pre_compare_single_file_and_explicit_single_selection_have_one_receipt(
    database, tmp_path
):
    import hashlib
    import json

    async with sqlite_session(database, tmp_path) as db:
        await db.run_sync(migrate)
        loans._STARTS.clear()
        payload = form()
        receipt = await loans.receive(payload, request(), Response(), db)
        intake = await db.get(PublicUnderwritingIntake, receipt.reference)
        legacy = dict(intake.intake_state)
        legacy.pop("requested_funding_programs")
        legacy["small_business_request_hash"] = hashlib.sha256(
            json.dumps(
                payload.model_dump(
                    mode="json",
                    exclude={
                        "program_keys", "idempotency_key", "quidity_application", "quidity_consent", "quidity_environment", "use_of_funds",
                        # This field did not exist when legacy receipts were written.
                        "campaign_attribution",
                    },
                ),
                sort_keys=True,
                separators=(",", ":"),
            ).encode()
        ).hexdigest()
        intake.intake_state = legacy
        await db.commit()
        explicit = form(**(payload.model_dump() | {"program_keys": [payload.program_key]}))
        assert await loans.receive(explicit, request(), Response(), db) == receipt
        assert loans.funding_requests.requested_programs(intake) == [
            legacy["requested_funding_program"]
        ]


@pytest.mark.parametrize("labels", [
    {"utm_source": "meta", "utm_medium": "paid_social", "utm_campaign": "ultraflex_retarget", "utm_content": "image_b"},
    {"utm_source": "google", "utm_medium": "cpc", "utm_campaign": "ultraflex_pmax", "utm_content": "asset_en"},
    {"utm_source": "google", "utm_medium": "cpc", "utm_campaign": "ultraflex_search", "utm_content": "core_en"},
])
async def test_legacy_campaign_tags_are_frozen_without_changing_existing_receipts(database, tmp_path, labels):
    async with sqlite_session(database, tmp_path) as db:
        await db.run_sync(migrate)
        loans._STARTS.clear()
        payload = form(campaign_attribution={**labels, "unapproved": "discard"})
        receipt = await loans.receive(payload, request(), Response(), db)
        intake = await db.get(PublicUnderwritingIntake, receipt.reference)
        assert intake_source.source_for_intake(intake, include_paid_campaign=True)["paid_campaign"] == labels
        assert "campaign_attribution" not in intake.intake_state["small_business_loan_facts"]
        unchanged = form(**(payload.model_dump() | {"campaign_attribution": {
            "utm_source": "meta", "utm_medium": "paid_social", "utm_campaign": "ultraflex_retarget", "utm_content": "video_a",
        }}))
        assert await loans.receive(unchanged, request(), Response(), db) == receipt
        await db.refresh(intake)
        assert intake_source.source_for_intake(intake, include_paid_campaign=True)["paid_campaign"] == labels
        assert await db.scalar(select(func.count()).select_from(PublicUnderwritingIntake)) == 1
