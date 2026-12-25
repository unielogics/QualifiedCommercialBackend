from datetime import UTC, datetime
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
from fastapi import HTTPException
from pydantic import ValidationError
from starlette.requests import Request

from app.enums import Role
from app.models.working_capital_review import WorkingCapitalReview
from app.routers import quidity_reviews as desk
from app.schemas.quidity_review import FromProfile, ReviewRequest, Verification
from app.tests.quidity_policy_fixture import sample_metadata


def sample(**changes):
    return ReviewRequest(
        **{
            "idempotency_key": uuid4(),
            "business_name": "Sample Supply Co",
            "full_name": "Example Applicant",
            "email": "owner@example.com",
            "phone": "2025550160",
            "years_in_business": 7,
            "annual_revenue": 573219,
            "monthly_revenue": 47619,
            "average_daily_balance": 19234,
            "credit_score": 719,
            "industry_description": "Synthetic sample activity",
            "sic_code": "1234",
            "naics_code": "111110",
            "email_consent": True,
            "sms_consent": True,
            **changes,
        }
    )


def request():
    return Request({"type": "http", "headers": [], "client": ("192.0.2.3", 2)})


@pytest.fixture
def environment(monkeypatch):
    desk._STARTS.clear()
    published = NS(playbook=NS(rules={}, version=1), metadata=sample_metadata())
    publish = AsyncMock(return_value=published)
    monkeypatch.setattr(desk.quidity_published_screen, "load_published_policy", publish)
    monkeypatch.setattr(
        desk.quidity_published_screen,
        "screen_from_policy",
        lambda policy, facts: (
            {
                "screen": "potential_fit" if facts.get("credit_score") else "review",
                "reasons": ["Internal policy outcome"],
                "criteria_version": policy.playbook.version,
            }
            if policy
            else {"screen": "review", "reasons": ["Unavailable"], "criteria_version": None}
        ),
    )

    async def for_profiles(db, ids):
        return {key: await publish(db) for key in ids}

    monkeypatch.setattr(
        desk.quidity_published_screen, "policies_for_profiles", for_profiles, raising=False
    )
    access = AsyncMock()
    monkeypatch.setattr(desk.application_profiles, "load_profile", access)
    db = AsyncMock()
    db.add = Mock()
    db.add_all = Mock()
    db.get.return_value = None
    return db, publish, access


@pytest.mark.asyncio
@pytest.mark.parametrize("sms", [False, True])
async def test_receive_links_file_and_replay_never_exposes_staff_notes(environment, sms):
    db, _published, _access = environment
    before = sample(sms_consent=sms)
    response = await desk.receive(before, request(), db)
    row = next(
        call.args[0]
        for call in db.add.call_args_list
        if isinstance(call.args[0], WorkingCapitalReview)
    )
    assert response["reference"] == row.id and response["status"] == "received"
    assert "Internal policy outcome" not in response["reasons"]
    assert row.applicant_data["sic_code"] == "1234"
    assert row.consent["email"] and row.consent["sms"] is sms
    assert set(response) == {"reference", "screen", "status", "reasons"}
    row.screening = {
        "screen": "review",
        "reasons": ["Internal-only review detail."],
        "criteria_version": 2,
    }
    db.get.return_value = row
    assert await desk.receive(before, request(), db) == response
    with pytest.raises(HTTPException, match="changed"):
        await desk.receive(
            before.model_copy(update={"business_name": "Other company"}), request(), db
        )
    assert db.commit.await_count == 1


@pytest.mark.asyncio
async def test_withdrawn_program_cannot_capture_new_inquiry(environment):
    db, published, _access = environment
    published.return_value = None
    db.scalar.return_value = uuid4()  # Retired catalog or previously released criteria.
    with pytest.raises(HTTPException) as err:
        await desk.receive(sample(), request(), db)
    assert err.value.status_code == 503
    db.commit.assert_not_awaited()


@pytest.mark.asyncio
async def test_pending_file_is_received_reviewable_and_rescreened_on_first_publication(environment):
    from app.models.application_profile import ApplicationProfile

    db, published, access = environment
    active_version = published.return_value
    published.return_value = None
    db.scalar.return_value = None
    profile_id = uuid4()

    def assign_profile_id():
        for call in db.add.call_args_list:
            if isinstance(call.args[0], ApplicationProfile):
                call.args[0].id = profile_id

    db.flush.side_effect = assign_profile_id
    receipt = await desk.receive(sample(), request(), db)
    profile = next(call.args[0] for call in db.add.call_args_list if isinstance(call.args[0], ApplicationProfile))
    assert profile.forecast_fee_points == 4 and profile.deal_budget["rows"][0]["method"] == "percent"
    assert profile.deal_budget["rows"][0]["source_ref"] == "qc_fee_default:v1:general"
    row = next(call.args[0] for call in db.add.call_args_list if isinstance(call.args[0], WorkingCapitalReview))
    assert receipt["reference"] == row.id and receipt["screen"] == "review"
    assert row.profile_id == profile_id and row.initial_screening["criteria_version"] is None
    assert row.status == "received"
    db.get.return_value = db.scalar.return_value = row
    db.scalars.return_value = [row]
    actor = NS(id=uuid4(), role=Role.LOAN_EXEC)
    assert (await desk.queue(db, actor))["items"][0]["profile_id"] == profile_id
    item = await desk.get_review(row.id, db, actor)
    access.assert_awaited_with(db, profile_id, actor)
    assert item["criteria_version"] is None
    note = {"facts": {"guarantor_count": 1}, "note": "Confirmed owner count.", "expected_revision": 0}
    with pytest.raises(HTTPException, match="Publish criteria"):
        await desk.verify(row.id, Verification(**note, disposition="ready_for_underwriting"), db, actor)
    saved = await desk.verify(row.id, Verification(**note), db, actor)
    assert saved["review_status"] == "needs_information" and saved["revision"] == 1
    published.return_value = active_version
    after = await desk.get_review(row.id, db, actor)
    assert after["criteria_version"] == active_version.playbook.version
    assert after["criteria_changed_since_review"] and after["guarantor_count"] == 1
    assert row.initial_screening["criteria_version"] is None


@pytest.mark.asyncio
async def test_intake_distinguishes_first_setup_from_a_withdrawn_program():
    from sqlalchemy import create_engine

    from app.services.quidity_published_screen import intake_closed_without_policy

    engine = create_engine("sqlite://")
    with engine.begin() as session:
        session.exec_driver_sql("CREATE TABLE funding_program_catalog (id TEXT, program_key TEXT, status TEXT)")
        session.exec_driver_sql("CREATE TABLE ai_playbook_templates (id TEXT, funding_program_id TEXT, playbook_type TEXT, status TEXT, published_at TEXT)")

        async def scalar(query):
            return session.scalar(query)

        db = NS(scalar=scalar)
        assert not await intake_closed_without_policy(db)
        catalog_id = uuid4().hex
        session.exec_driver_sql("INSERT INTO funding_program_catalog VALUES (?, 'quidity_working_capital', 'active')", (catalog_id,))
        session.exec_driver_sql("INSERT INTO ai_playbook_templates VALUES (?, ?, 'loan_product', 'draft', NULL)", (uuid4().hex, catalog_id))
        assert not await intake_closed_without_policy(db)
        session.exec_driver_sql("UPDATE ai_playbook_templates SET status='archived'")
        assert await intake_closed_without_policy(db)
        session.exec_driver_sql("DELETE FROM ai_playbook_templates")
        session.exec_driver_sql("UPDATE funding_program_catalog SET status='retired'")
        assert await intake_closed_without_policy(db)


def test_receipts_do_not_distinguish_private_eligibility_outcomes():
    outcomes = ["potential_fit", "outside_guidelines", "review"]
    receipts = []
    for outcome in outcomes:
        row = NS(
            id=uuid4(),
            request_hash="same",
            applicant_data={"locale": "es"},
            initial_screening={"screen": outcome, "reasons": ["Private criterion"]},
        )
        receipt = desk.received(row, "same")
        assert receipt.pop("reference") == row.id
        assert receipt["screen"] == "review" and "Private criterion" not in str(receipt)
        assert "potential_fit" not in str(receipt) and "outside_guidelines" not in str(receipt)
        receipts.append(receipt)
    assert receipts[0] == receipts[1] == receipts[2]


def test_application_cannot_supply_verification_controls_or_partner_data():
    for values in (
        {"industry_review_verified": True},
        {"bank_share_consent": True},
        {"sms_consent": 1},
        {"email_consent": False},
    ):
        with pytest.raises(ValidationError):
            sample(**values)
    with pytest.raises(ValidationError):
        Verification(
            facts={"email": "other@example.com"}, note="Alter contact", expected_revision=0
        )


def test_naics_search_excludes_tax_aggregates_and_preserves_source_ids():
    assert desk.naics_search("111110")[0]["code"] == "111110"
    assert not desk.naics_search("212200")


@pytest.mark.asyncio
async def test_staff_review_requires_complete_facts_and_prevents_lost_updates(environment):
    db, _published, _access = environment
    initial = sample().model_dump(
        mode="json", exclude={"idempotency_key", "sms_consent", "email_consent"}
    )
    row = WorkingCapitalReview(
        id=uuid4(),
        profile_id=uuid4(),
        applicant_data=initial,
        verification={},
        consent={},
        status="received",
        revision=0,
        screening={"criteria_version": 1},
        created_at=datetime.now(UTC),
    )
    db.scalar.return_value = row
    actor = NS(id=uuid4(), role=Role.LOAN_EXEC)
    base = {
        "note": "Matched application and reviewed supporting documents.",
        "expected_revision": 0,
    }
    with pytest.raises(HTTPException, match="guarantor"):
        await desk.verify(
            row.id, Verification(facts={}, disposition="ready_for_underwriting", **base), db, actor
        )
    facts = {
        "guarantor_count": 1,
        "guarantor_ownership_pct": 100,
        "competitor_payoff_positions": 0,
        "net_proceeds_pct": 100,
    }
    payload = Verification(facts=facts, disposition="ready_for_underwriting", **base)
    result = await desk.verify(row.id, payload, db, actor)
    assert result["status"] == "ready_for_underwriting" and not result["review_blockers"]
    assert row.verification["facts"]["annual_revenue"] == initial["annual_revenue"]
    assert await desk.verify(row.id, payload, db, actor) == result
    assert db.commit.await_count == 1
    with pytest.raises(HTTPException) as err:
        await desk.verify(
            row.id,
            Verification(facts={}, expected_revision=0, note="Reopen for missing data."),
            db,
            actor,
        )
    assert err.value.status_code == 409
    outside = Verification(
        facts={"annual_revenue": 10},
        note="Corrected from supporting return.",
        expected_revision=1,
        disposition="outside_guidelines",
    )
    changed = await desk.verify(row.id, outside, db, actor)
    assert changed["review_status"] == "outside_guidelines"
    assert row.applicant_data["annual_revenue"] == 573219 and row.revision == 2


@pytest.mark.asyncio
async def test_file_scope_checked_before_review_data_or_creation(environment):
    db, _published, access = environment
    access.side_effect = HTTPException(404, "Application file not found")
    actor = NS(id=uuid4(), role=Role.LOAN_EXEC)
    db.get.return_value = NS(profile_id=uuid4())
    with pytest.raises(HTTPException) as err:
        await desk.get_review(uuid4(), db, actor)
    assert err.value.status_code == 404
    with pytest.raises(HTTPException):
        await desk.from_profile(FromProfile(profile_id=uuid4()), db, actor)
    db.commit.assert_not_awaited()


@pytest.mark.asyncio
async def test_starting_from_file_reuses_existing_review_and_does_not_invent_financials(
    environment, monkeypatch
):
    db, _published, access = environment
    file = NS(
        id=uuid4(),
        client_id=None,
        primary_bucket_id=None,
        intake_id=None,
        custom_industry=None,
        industry=None,
        naics_code=None,
        communication_locale="en",
    )
    access.return_value = file
    db.scalar.return_value = None
    monkeypatch.setattr(
        desk.application_programs,
        "profile_fit_context",
        AsyncMock(
            return_value={
                "annual_revenue": 573219,
                "credit_score": 731,
                "fact_sources": {
                    "annual_revenue": {"verification_status": "verified"},
                    "credit_score": {"verification_status": "estimated"},
                },
            }
        ),
    )
    actor = NS(id=uuid4(), role=Role.LOAN_EXEC)
    payload = FromProfile(profile_id=file.id)
    result = await desk.from_profile(payload, db, actor)
    assert result["annual_revenue"] == 573219 and result.get("credit_score") is None
    assert result["profile_id"] == file.id and result["screen"] == "review"
    row = next(
        call.args[0]
        for call in db.add.call_args_list
        if isinstance(call.args[0], WorkingCapitalReview)
    )
    db.scalar.return_value = row
    assert (await desk.from_profile(payload, db, actor))["id"] == row.id
    assert db.commit.await_count == 1


def test_review_routes_end_at_staff_verification():
    paths = {route.path for route in [*desk.public.routes, *desk.admin.routes]}
    assert not any(
        any(word in path for word in ("/send", "bank-disclosure", "authorization", "reconcile"))
        for path in paths
    )


def test_review_migration_round_trip_and_profile_identity():
    from importlib.util import module_from_spec, spec_from_file_location
    from pathlib import Path

    import sqlalchemy as sa
    from alembic.migration import MigrationContext
    from alembic.operations import Operations
    from sqlalchemy.exc import IntegrityError

    spec = spec_from_file_location(
        "review_migration",
        Path(__file__).resolve().parents[2] / "alembic/versions/0295_working_capital_reviews.py",
    )
    revision = module_from_spec(spec)
    spec.loader.exec_module(revision)
    engine = sa.create_engine("sqlite://")
    with engine.begin() as conn:
        conn.exec_driver_sql("CREATE TABLE application_profiles (id CHAR(32) PRIMARY KEY)")
        with Operations.context(MigrationContext.configure(conn)):
            revision.upgrade()
        table = WorkingCapitalReview.__table__
        profile_id = uuid4()
        record = {
            "id": uuid4(),
            "profile_id": profile_id,
            "request_hash": "a" * 64,
            "applicant_data": {},
            "consent": {},
            "initial_screening": {"screen": "review"},
            "screening": {"screen": "review"},
            "verification": {},
        }
        conn.execute(table.insert(), record)
        assert conn.execute(sa.select(table.c.status, table.c.revision)).one() == ("received", 0)
        with pytest.raises(IntegrityError):
            conn.execute(table.insert(), record | {"id": uuid4()})
        with Operations.context(MigrationContext.configure(conn)):
            revision.downgrade()
        assert not sa.inspect(conn).has_table("working_capital_reviews")


@pytest.mark.asyncio
async def test_optional_processing_selection_is_saved_without_financing_routing(
    monkeypatch, environment
):
    from app.routers import business_capital

    save = AsyncMock(return_value={"status": "received"})
    environment[1].return_value.playbook.rules["public_working_capital"] = {
        "processing_industries": {
            "industries": [{"id": "public-example", "label": "Example activity"}]
        }
    }
    monkeypatch.setattr(business_capital, "save_contact_referral", save)
    request_body = {
        "full_name": "Example Owner",
        "idempotency_key": uuid4(),
        "consent": True,
        "email": "owner@example.com",
        "merchant_industry_id": "public-example",
        "merchant_naics_code": "111110",
    }
    await business_capital.referral(business_capital.ContactRequest(**request_body), object())
    assert save.await_args.kwargs["merchant_context"]["id"] == "public-example"
    assert save.await_args.args[0].program_key is None
    with pytest.raises(HTTPException):
        await business_capital.referral(
            business_capital.ContactRequest(
                **(request_body | {"merchant_industry_id": "unlisted-id"})
            ),
            object(),
        )


def test_prior_ready_status_is_held_if_applicable_criteria_change(environment):
    row = WorkingCapitalReview(
        id=uuid4(),
        profile_id=uuid4(),
        applicant_data=sample().model_dump(mode="json"),
        verification={"facts": {"industry_review_verified": True}},
        consent={},
        revision=1,
        status="ready_for_underwriting",
        screening={"screen": "potential_fit", "criteria_version": 0},
        created_at=datetime.now(UTC),
    )
    item = desk.queue_item(row, environment[1].return_value)
    assert item["review_status"] == "needs_information"
    assert item["disposition"] == "ready_for_underwriting"
    assert item["criteria_changed_since_review"]
    assert item.get("industry_review_verified") is None
    assert any("current program criteria" in note for note in item["review_blockers"])


@pytest.mark.asyncio
async def test_staff_directory_uses_access_checked_file_version(environment, monkeypatch):
    db, published, access = environment
    profile_id = uuid4()
    current, pinned = published.return_value, NS(metadata=sample_metadata())
    pinned.metadata["processing_industries"]["industries"][0]["label"] = "Pinned catalog entry"
    resolver = AsyncMock(return_value={profile_id: pinned})
    monkeypatch.setattr(desk.quidity_published_screen, "policies_for_profiles", resolver)
    response = await desk.staff_processing_industries(db, NS(role=Role.LOAN_EXEC), profile_id)
    assert response["industries"][0]["label"] == "Pinned catalog entry"
    assert (
        current.metadata["processing_industries"]["industries"][0]["label"]
        != "Pinned catalog entry"
    )
    access.assert_awaited_once()
    resolver.assert_awaited_once_with(db, [profile_id])


def test_staff_validation_rejects_removed_restriction_flags():
    policy = sample_metadata()
    allowed = {rule["id"] for rule in policy["financing_industries"]["restrictions"]}
    chosen = {"business_activity_flags": [next(iter(allowed))]}
    desk.validate_industry(chosen, policy["processing_industries"], flag_ids=allowed)
    with pytest.raises(HTTPException, match="applicable program version"):
        desk.validate_industry(chosen, policy["processing_industries"], flag_ids=set())


@pytest.mark.asyncio
async def test_pricing_quote_honors_pinned_version_and_independently_published_terms(
    environment, monkeypatch
):
    from app.schemas.quidity_review import PricingRequest
    from app.services import funding_programs

    db, _published, access = environment
    actor = NS(role=Role.LOAN_EXEC)
    profile_id, program_id = uuid4(), uuid4()
    metadata = sample_metadata()
    metadata["pricing"]["weekly_origination_pct"] = 7.13
    pinned = NS(playbook=NS(version=6, funding_program_id=program_id), metadata=metadata)
    monkeypatch.setattr(
        desk.quidity_published_screen,
        "policies_for_profiles",
        AsyncMock(return_value={profile_id: pinned}),
    )
    terms = NS(pricing_basis="file_specific", disclosures=list(metadata["pricing_disclosures"]))
    monkeypatch.setattr(
        funding_programs,
        "commercial_terms_by_program",
        AsyncMock(return_value={program_id: [terms]}),
    )
    quote = PricingRequest(payment_frequency="weekly", enhanced=False)
    result = await desk.quote(quote, actor, db, profile_id)
    assert float(result["origination_fee_pct"]) == 7.13
    access.assert_awaited_once_with(db, profile_id, actor)
    terms.disclosures = ["Conflicting agreement"]
    with pytest.raises(HTTPException) as err:
        await desk.quote(quote, actor, db, profile_id)
    assert err.value.status_code == 409


@pytest.mark.asyncio
async def test_full_catalog_requires_staff_and_public_projection_requires_explicit_rows(
    environment,
):
    from fastapi import FastAPI
    from httpx import ASGITransport, AsyncClient

    from app.deps import get_current_user

    app = FastAPI()
    app.include_router(desk.public)
    app.include_router(desk.admin)
    app.dependency_overrides[get_current_user] = lambda: NS(role=Role.CLIENT)
    app.dependency_overrides[desk.get_db] = lambda: environment[0]
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        for path in (
            "/admin/working-capital/financing-industries",
            "/admin/working-capital/industries",
        ):
            assert (await client.get(path)).status_code == 403
        public = await client.get("/public/working-capital/financing-industries")
        assert public.status_code == 200 and public.json()["preferred"] == []
        assert (await client.get("/public/working-capital/industries")).json()["industries"] == []
        definition = environment[1].return_value
        definition.playbook.rules["public_working_capital"] = {
            "processing_industries": {
                "industries": [
                    {
                        "id": "example",
                        "label": "Example activity",
                        "processingInsight": "Internal analysis",
                        "reviewPrompt": "Staff question",
                        "naics": [
                            {
                                "code": "111110",
                                "label": "Public label",
                                "sourceLabel": "Internal source",
                            }
                        ],
                    }
                ]
            }
        }
        visible = (await client.get("/public/working-capital/industries")).json()["industries"]
        assert visible == [
            {
                "id": "example",
                "label": "Example activity",
                "naics": [{"code": "111110", "label": "Public label"}],
            }
        ]
        app.dependency_overrides[get_current_user] = lambda: NS(role=Role.LOAN_EXEC)
        private = await client.get("/admin/working-capital/financing-industries")
        assert (
            private.status_code == 200
            and private.json()["restrictions"]
            == definition.metadata["financing_industries"]["restrictions"]
        )


def test_guide_uses_selected_rules_and_separates_edited_terms_from_source_options():
    from app.services import quidity_staff_guide as guide

    metadata = sample_metadata() | {
        "pricing_disclosures": ["Synthetic published pricing disclosure."]
    }

    playbook = NS(
        version=7,
        rules={
            "fit": {"all": [{"field": "quidity_annual_revenue", "op": "gte", "value": 681234}]},
            "baseline": {"source_notes": ["Staff reference"]},
        },
    )
    terms = NS(
        version=3,
        pricing_basis="file_specific",
        disclosures=list(metadata["pricing_disclosures"]),
        effective_date="2030-01-01",
        source_reference="Guide",
    )
    rows = [NS(label="Staff check", completion_criteria="Confirm file evidence", objective_text="")]
    item = guide.guide(playbook, rows, terms, "Working capital", metadata)
    assert item["criteria_version"] == 7 and "$681,234" in item["screening_rows"][0]["guidance"]
    assert (
        len(item["pricing_rows"]) == 3
        and item["review_rows"][0]["guidance"] == "Confirm file evidence"
    )
    terms.disclosures += ["A file-specific change applies."]
    new = guide.guide(playbook, rows, terms, "Working capital", metadata)
    assert not new["pricing_rows"] and not new["supports_pricing_quote"]
    assert new["pricing_disclosures"][-1] == "A file-specific change applies."


@pytest.mark.asyncio
async def test_private_working_capital_terms_do_not_appear_in_general_public_catalog(monkeypatch):
    from app.services import funding_programs, public_funding_programs

    row = NS(
        id=uuid4(),
        program_key=desk.PROGRAM,
        name="Working capital",
        public_slug="quidity-working-capital",
        short_description="Business working capital",
        display_order=0,
    )
    monkeypatch.setattr(funding_programs, "catalog_rows", AsyncMock(return_value=[row]))
    monkeypatch.setattr(funding_programs, "scopes_by_program", AsyncMock(return_value={}))
    monkeypatch.setattr(
        funding_programs,
        "commercial_terms_by_program",
        AsyncMock(return_value={row.id: [NS(source_reference="Internal")]}),
    )
    public = await public_funding_programs.public_catalog(AsyncMock())
    assert len(public) == 1 and public[0].commercial_terms is None
