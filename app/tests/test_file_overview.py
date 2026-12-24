"""Files overview is a current, read-only summary of an independently dated cohort."""
from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI, HTTPException
from sqlalchemy import event, func, select

from app.db import get_db
from app.deps import get_current_user
from app.enums import Role
from app.models.application_profile import ApplicationProfile
from app.models.bucket import Bucket, BucketFile, BucketRequestedDocument
from app.models.financial_form_version import (
    FinancialFormDraft,
    FinancialFormFamily,
    FinancialFormVersion,
)
from app.models.public_underwriting_intake import PublicUnderwritingIntake
from app.routers.dealer_ai_intake import admin_router
from app.services import file_overview as overview
from app.services import locked_file_requests
from app.tests._sqlite_schema import sqlite_session, sqlite_template
from app.tests.test_canonical_fee_economics import cost


@pytest.fixture(scope="module")
def template_database(tmp_path_factory):
    return sqlite_template(tmp_path_factory, "file_overview")


@pytest.fixture
async def db(template_database, tmp_path):
    async with sqlite_session(template_database, tmp_path) as session:
        yield session


def intake(bucket, **changes):
    return PublicUnderwritingIntake(id=uuid4(), bucket_id=bucket.id, full_name="Synthetic business",
        email="synthetic@example.com", token_hash=uuid4().hex, requested_loan_amount=100000,
        created_at=datetime(2026, 12, 3, 12, tzinfo=UTC), **changes)


async def add_file(db, *, status="collecting", profile_status=None, fee_rows=None, currency="USD", archived=False, **changes):
    bucket = Bucket(id=uuid4(), name="Synthetic room", archived_at=datetime(2026, 12, 4, tzinfo=UTC) if archived else None)
    row = intake(bucket, status=status, **changes)
    db.add_all([bucket, row])
    profile = None
    if profile_status is not None or fee_rows is not None:
        profile = ApplicationProfile(intake_id=row.id, primary_bucket_id=bucket.id, underwriting_status=profile_status or "submitted",
            deal_budget={"revision": 2, "currency": currency, "rows": fee_rows if fee_rows is not None else [cost(method="percent", value=4)]})
        db.add(profile)
    await db.flush()
    return row, bucket, profile


def client_for(db, role=Role.SUPER_ADMIN):
    app = FastAPI()
    app.include_router(admin_router)
    app.dependency_overrides[get_db] = lambda: db
    app.dependency_overrides[get_current_user] = lambda: NS(id=uuid4(), role=role)
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")


PARAMS = {"date_from": "2026-12-01", "date_to": "2026-12-31", "timezone": "America/New_York"}


def test_period_defaults_to_current_local_month_and_inclusive_end_is_dst_aware():
    result = overview.reporting_period(now=datetime(2026, 12, 1, 2, tzinfo=UTC))
    assert result.date_from == date(2026, 11, 1) and result.date_to == date(2026, 11, 30)
    assert result.starts_at == datetime(2026, 11, 1, 4, tzinfo=UTC)
    spring = overview.reporting_period(date(2026, 3, 8), date(2026, 3, 8))
    fall = overview.reporting_period(date(2026, 11, 1), date(2026, 11, 1))
    assert spring.ends_before - spring.starts_at == timedelta(hours=23)
    assert fall.ends_before - fall.starts_at == timedelta(hours=25)
    assert overview.reporting_period(date(2027, 1, 1), date(2027, 1, 3)).date_to == date(2027, 1, 3)


@pytest.mark.parametrize("args", [
    (date(2026, 12, 2), date(2026, 12, 1), "America/New_York"),
    (None, None, "Unknown/Timezone"), (date.max, date.max, "UTC"),
])
def test_invalid_reporting_ranges_are_rejected(args):
    with pytest.raises(HTTPException) as error:
        overview.reporting_period(*args)
    assert error.value.status_code == 422


async def test_summary_is_cross_page_and_lifecycle_counts_are_exclusive(db):
    room = Bucket(id=uuid4(), name="Synthetic large cohort")
    db.add(room)
    db.add_all([intake(room) for _ in range(501)])
    await add_file(db, profile_status="approved")
    await add_file(db, profile_status="denied")
    await add_file(db, profile_status="closed_lost")
    await add_file(db, profile_status="closed_won", status="denied")
    await add_file(db, profile_status="closed_won", archived=True)
    await db.commit()
    before = await db.scalar(select(func.count()).select_from(ApplicationProfile))
    async with client_for(db) as client:
        response = await client.get("/admin/ai-underwriter-leads/overview", params={**PARAMS, "limit": 1, "offset": 500, "archived_filter": "active", "status_filter": "denied"})
    assert response.status_code == 200, response.text
    result = response.json()
    assert result["files"] == {"total": 506, "active": 501, "approved": 1, "denied": 1, "closed": 1, "funded": 1, "archived": 1}
    assert result["requested_loan"]["known_count"] == 506 and result["requested_loan"]["average_amount"] == 100000
    assert result["potential_earnings"]["open_file_count"] == 502
    assert result["potential_earnings"]["total_amount"] == 502 * 4000
    assert result["pipeline_earnings"] == result["potential_earnings"]
    assert await db.scalar(select(func.count()).select_from(ApplicationProfile)) == before


async def test_pipeline_keeps_older_open_files_when_reporting_dates_change(db, monkeypatch):
    old_active, active_bucket, _ = await add_file(db, fee_rows=[cost(value=10000)])
    old_active.created_at = datetime(2026, 11, 5, tzinfo=UTC)
    old_approved, _, _ = await add_file(db, profile_status="approved", fee_rows=[cost(value=2500)])
    old_approved.created_at = datetime(2026, 10, 5, tzinfo=UTC)
    await add_file(db, profile_status="closed_won", fee_rows=[cost(value=90000)])
    for status in ("closed_won", "denied", "closed_lost"):
        closed, _, _ = await add_file(db, profile_status=status, fee_rows=[cost(value=99999)])
        closed.created_at = datetime(2026, 11, 5, tzinfo=UTC)
    archived, _, _ = await add_file(db, archived=True, fee_rows=[cost(value=99999)])
    archived.created_at = datetime(2026, 11, 5, tzinfo=UTC)
    db.add(BucketRequestedDocument(bucket_id=active_bucket.id, name="Older open ask", required=True, status="requested"))
    await db.commit()
    db.expunge_all()
    original = overview.projections.project
    calls = []
    def project_once(*args, **kwargs):
        calls.append(kwargs["identity"])
        return original(*args, **kwargs)
    monkeypatch.setattr(overview.projections, "project", project_once)
    async with client_for(db) as client:
        december = (await client.get("/admin/ai-underwriter-leads/overview", params=PARAMS)).json()
        november = (await client.get("/admin/ai-underwriter-leads/overview", params={**PARAMS, "date_from": "2026-11-01", "date_to": "2026-11-30"})).json()
        future = (await client.get("/admin/ai-underwriter-leads/overview", params={**PARAMS, "date_from": "2027-01-01", "date_to": "2027-01-31"})).json()
    expected = {"total_amount": 12500, "known_subtotal": 12500, "known_count": 2,
        "unknown_count": 0, "excluded_currency_count": 0, "open_file_count": 2, "currency": "USD"}
    assert december["pipeline_earnings"] == november["pipeline_earnings"] == future["pipeline_earnings"] == expected
    assert december["files"]["total"] == december["files"]["funded"] == 1
    assert december["potential_earnings"]["total_amount"] == 0
    assert november["potential_earnings"]["total_amount"] == 10000
    assert november["missing_items"]["total"] == 1
    assert december["missing_items"]["total"] == future["missing_items"]["total"] == 0
    assert future["files"]["total"] == future["potential_earnings"]["total_amount"] == 0
    assert len(calls) == 6 and len(set(calls)) == 2
    assert not db.new and not db.dirty and not db.deleted


async def test_undated_pipeline_retains_unknown_currency_and_known_zero_coverage(db):
    for fee, currency in ((4000, "USD"), (0, "USD"), (None, "USD"), (6500, "EUR")):
        row, _, _ = await add_file(db, fee_rows=[cost(value=fee)], currency=currency)
        row.created_at = datetime(2025, 1, 5, tzinfo=UTC)
    await db.commit()
    result = await overview.read(db, period=overview.reporting_period(date(2026, 12, 1), date(2026, 12, 31)))
    assert result.files.total == result.potential_earnings.total_amount == 0
    assert result.pipeline_earnings.model_dump() == {"total_amount": None, "known_subtotal": 4000, "known_count": 2,
        "unknown_count": 1, "excluded_currency_count": 1, "open_file_count": 4, "currency": "USD"}


async def test_creation_interval_includes_last_local_day_but_not_next_midnight(db):
    period = overview.reporting_period(date(2026, 3, 8), date(2026, 3, 8))
    room = Bucket(id=uuid4(), name="Boundary room")
    db.add(room)
    for stamp in (period.starts_at - timedelta(microseconds=1), period.starts_at, period.ends_before - timedelta(microseconds=1), period.ends_before):
        row = intake(room)
        row.created_at = stamp
        db.add(row)
    await db.commit()
    result = await overview.read(db, period=period)
    assert result.files.total == 2


async def test_average_uses_corrected_requests_independent_of_fee_currency_and_never_proposal_or_accepted(db):
    _row, _bucket, profile = await add_file(db, fee_rows=[cost(value=500)], currency="EUR")
    profile.current_funding_request = {"requested_amount": "200000.00", "revision": 1}
    profile.financial_plan = {"new_loan_amount": 900000}
    profile.underwriting_accepted_amount = 800000
    zero, _, _ = await add_file(db)
    zero.requested_loan_amount = 0
    foreign, _, _ = await add_file(db)
    foreign.intake_state = {"current_funding_request": {"requested_amount": "300000", "currency": "EUR"}}
    await db.commit()
    result = await overview.read(db, period=overview.reporting_period(date(2026, 12, 1), date(2026, 12, 31)))
    assert result.requested_loan.model_dump() == {"average_amount": 200000, "total_amount": 200000, "known_count": 1, "unknown_count": 1, "excluded_currency_count": 1, "currency": "USD"}
    assert result.potential_earnings.excluded_currency_count == 1


async def test_potential_is_current_open_pricing_known_zero_and_partial_coverage_is_not_a_total(db):
    await add_file(db, fee_rows=[cost(method="percent", value=4)])
    await add_file(db, fee_rows=[cost(value=0)])
    await add_file(db, fee_rows=[cost(value=9000, enabled=False)])
    await add_file(db, fee_rows=[cost(value=None)])
    await add_file(db, fee_rows=[cost(value=6500)], currency="EUR")
    await add_file(db, profile_status="approved", fee_rows=[cost(value=1000)])
    for status in ("closed_won", "denied", "closed_lost"):
        await add_file(db, profile_status=status, fee_rows=[cost(value=99999)])
    await add_file(db, archived=True, fee_rows=[cost(value=99999)])
    await db.commit()
    result = await overview.read(db, period=overview.reporting_period(date(2026, 12, 1), date(2026, 12, 31)))
    assert result.potential_earnings.model_dump() == {"total_amount": None, "known_subtotal": 5000, "known_count": 4, "unknown_count": 1, "excluded_currency_count": 1, "open_file_count": 6, "currency": "USD"}


async def test_scope_filters_apply_before_all_statuses_and_ignore_ai_probability_as_a_decision(db, monkeypatch):
    partner = uuid4()
    first, _, _ = await add_file(db, business_name="Needle company", broker_id=partner, variant="dealer_gatekeeper_v1")
    first.result_snapshot = {"probability_status": "Not eligible"}
    second, _, _ = await add_file(db, business_name="Needle company", broker_id=partner, variant="dealer_gatekeeper_v1", profile_status="denied")
    second.result_snapshot = {"probability_status": "Not eligible"}
    old, _, _ = await add_file(db, business_name="Needle company", broker_id=partner, variant="dealer_gatekeeper_v1")
    old.created_at = datetime(2025, 1, 5, tzinfo=UTC)
    old.result_snapshot = {"probability_status": "Not eligible"}
    await add_file(db, business_name="Other company", broker_id=partner)
    await add_file(db, business_name="Needle company", broker_id=uuid4())
    await add_file(db, business_name="Needle company", broker_id=partner, variant="main_street_v1")
    await db.commit()
    summaries = AsyncMock(return_value={first.id: {"state": "opportunity"}, second.id: {"state": "opportunity"}, old.id: {"state": "opportunity"}})
    monkeypatch.setattr("app.services.funding_opportunity_projection.summaries_for_intakes", summaries)
    async with client_for(db) as client:
        response = await client.get("/admin/ai-underwriter-leads/overview", params={**PARAMS, "q": "Needle", "variant_filter": "dealer", "partner_user_id": str(partner), "probability_status": "Not eligible", "opportunity_filter": "opportunity"})
    assert response.status_code == 200, response.text
    assert response.json()["files"] == {"total": 2, "active": 1, "approved": 0, "denied": 1, "closed": 0, "funded": 0, "archived": 0}
    assert response.json()["pipeline_earnings"]["open_file_count"] == 2
    assert response.json()["pipeline_earnings"]["total_amount"] == 8000
    assert len(summaries.await_args.args[1]) == 3


async def test_saved_form_draft_stays_missing_and_published_slot_resolves_without_read_side_effects(db):
    row, bucket, profile = await add_file(db, profile_status="submitted")
    request = BucketRequestedDocument(id=uuid4(), bucket_id=bucket.id, name="Earnings plan", category="Operating expenses and earnings plan",
        required=True, status="requested", requirement_source={"kind": "file_request", "form_kind": "operating_plan"})
    pfs = BucketRequestedDocument(id=uuid4(), bucket_id=bucket.id, name="All owner statements", required=True, status="requested")
    done = BucketRequestedDocument(bucket_id=bucket.id, name="Closed old ask", required=True, status="closed")
    optional = BucketRequestedDocument(bucket_id=bucket.id, name="Optional", required=False, status="requested")
    family = FinancialFormFamily(id=uuid4(), profile_id=profile.id, kind="operating_plan", identity_key="current", label="Earnings plan")
    draft = FinancialFormDraft(family_id=family.id, body={"private_note": "Synthetic draft"}, revision=2)
    # One owner's filed PDF is insufficient while the all-owner slot remains open.
    filed = BucketFile(bucket_id=bucket.id, requested_document_id=pfs.id, file_name="Owner one.pdf", content_type="application/pdf", size_bytes=1, s3_key="synthetic/owner.pdf", status="uploaded")
    db.add_all([request, pfs, done, optional, family, draft, filed])
    await db.commit()
    period = overview.reporting_period(date(2026, 12, 1), date(2026, 12, 31))
    assert (await overview.read(db, period=period)).missing_items.model_dump() == {"total": 2, "files_with_missing": 1, "open_file_count": 1}
    version = FinancialFormVersion(id=uuid4(), family_id=family.id, version_number=1, schema_version="synthetic", body={"saved": True}, key_facts={}, body_sha256="a" * 64, source="desk", status="published")
    db.add(version)
    family.current_version_id = version.id
    request.status = "uploaded"
    pfs.status = "uploaded"
    await db.commit()
    statements = []
    def capture(_conn, _cursor, sql, _params, _context, _many):
        statements.append(sql)
    event.listen(db.bind.sync_engine, "before_cursor_execute", capture)
    try:
        result = await overview.read(db, period=period)
    finally:
        event.remove(db.bind.sync_engine, "before_cursor_execute", capture)
    assert result.missing_items.total == 0
    assert draft.revision == 2 and version.body == {"saved": True} and row.status == "collecting"
    assert not db.new and not db.dirty and not db.deleted
    assert not any(sql.lstrip().upper().startswith(("INSERT", "UPDATE", "DELETE")) for sql in statements)
    assert not any("issued_pdf_bytes" in sql or "loan_agreement_pdf_bytes" in sql or "financial_form_drafts" in sql for sql in statements)


async def test_empty_and_all_unknown_cohorts_are_distinct_and_route_is_staff_scoped(db):
    async with client_for(db) as client:
        empty = await client.get("/admin/ai-underwriter-leads/overview", params=PARAMS)
        assert empty.status_code == 200
        assert empty.json()["requested_loan"]["average_amount"] is None
        assert empty.json()["potential_earnings"]["total_amount"] == 0
        assert empty.json()["pipeline_earnings"]["total_amount"] == 0
        assert empty.json()["files"]["total"] == 0
        assert (await client.get("/admin/ai-underwriter-leads/overview", params={**PARAMS, "date_to": "2026-02-30"})).status_code == 422
    row, _, _ = await add_file(db)
    row.requested_loan_amount = None
    await db.commit()
    result = await overview.read(db, period=overview.reporting_period(date(2026, 12, 1), date(2026, 12, 31)))
    assert result.potential_earnings.total_amount is None and result.potential_earnings.known_subtotal == 0
    async with client_for(db, Role.LOAN_EXEC) as client:
        assert (await client.get("/admin/ai-underwriter-leads/overview", params=PARAMS)).status_code == 200
    for role in (Role.BROKER, Role.CLIENT, Role.DEALER_PARTNER):
        async with client_for(db, role) as client:
            assert (await client.get("/admin/ai-underwriter-leads/overview", params=PARAMS)).status_code == 403


async def test_batch_query_count_does_not_grow_per_file_and_profile_handoff_uses_exact_owner(db):
    from app.dealer_os.models import DealerBusiness
    first, bucket, _ = await add_file(db)
    dealer = DealerBusiness(id=uuid4(), name="Synthetic dealer", handoff_intake_id=first.id)
    profile = ApplicationProfile(dealer_id=dealer.id, primary_bucket_id=bucket.id, underwriting_status="approved",
        current_funding_request={"revision": 1, "requested_amount": "250000.00"},
        deal_budget={"revision": 1, "currency": "USD", "rows": [cost(method="percent", value=4)]})
    db.add_all([dealer, profile])
    await db.commit()
    statements = []
    def capture(_conn, _cursor, sql, _params, _context, _many):
        statements.append(sql)
    engine = db.bind.sync_engine
    event.listen(engine, "before_cursor_execute", capture)
    period = overview.reporting_period(date(2026, 12, 1), date(2026, 12, 31))
    try:
        result = await overview.read(db, period=period)
        assert result.files.approved == 1 and result.requested_loan.average_amount == 250000
        assert result.potential_earnings.total_amount == 10000
        first_count = len(statements)
        event.remove(engine, "before_cursor_execute", capture)
        for _ in range(9):
            await add_file(db, profile_status="submitted")
        await db.commit()
        statements.clear()
        event.listen(engine, "before_cursor_execute", capture)
        result = await overview.read(db, period=period)
        assert result.files.total == 10 and len(statements) == first_count
        assert not any(sql.lstrip().upper().startswith(("INSERT", "UPDATE", "DELETE")) for sql in statements)
        assert not any("issued_pdf_bytes" in sql or "loan_agreement_pdf_bytes" in sql for sql in statements)
    finally:
        event.remove(engine, "before_cursor_execute", capture)


async def test_locked_copy_batch_preserves_separate_rooms_and_drops_obsolete_sources():
    source_id, room_a, room_b = uuid4(), uuid4(), uuid4()
    def request(room, value="current"):
        return NS(id=uuid4(), bucket_id=room, status="requested", created_at=datetime(2026, 1, 1, tzinfo=UTC),
            requirement_source={"kind": locked_file_requests.REQUEST_KIND, "source_file_id": str(source_id), "source_content_hash": value})
    first, second, old = request(room_a), request(room_b), request(room_a, "old")
    source = NS(id=source_id, content_hash="current", extraction_reason="password_protected_pdf")
    def rows(values):
        return NS(scalars=lambda: NS(all=lambda: values))
    db = NS(execute=AsyncMock(side_effect=[rows([source]), rows([]), rows([])]))
    result = await locked_file_requests.current_public_request_documents(db, [first, second, old])
    assert result == [first, second]
    assert db.execute.await_count == 3


async def test_closed_only_cohort_skips_projection_and_historical_financial_context(db, monkeypatch):
    for status in ("closed_won", "denied", "closed_lost"):
        await add_file(db, profile_status=status)
    await add_file(db, archived=True, profile_status="approved")
    await db.commit()
    def unexpected(*_args, **_kwargs):
        raise AssertionError("Closed files do not need a fee projection")
    monkeypatch.setattr(overview.projections, "project", unexpected)
    monkeypatch.setattr(overview.projections, "bulk_contexts", AsyncMock(side_effect=unexpected))
    statements = []
    def capture(_conn, _cursor, sql, _params, _context, _many):
        statements.append(sql)
    event.listen(db.bind.sync_engine, "before_cursor_execute", capture)
    try:
        result = await overview.read(db, period=overview.reporting_period(date(2026, 12, 1), date(2026, 12, 31)))
    finally:
        event.remove(db.bind.sync_engine, "before_cursor_execute", capture)
    assert result.files.total == 4 and result.requested_loan.average_amount == 100000
    assert result.potential_earnings.total_amount == 0 and result.missing_items.total == 0
    overview.projections.bulk_contexts.assert_not_awaited()
    assert not any("production_term_sheets" in sql or "application_term_sheets" in sql or "issued_pdf_bytes" in sql or "bucket_ai_reviews" in sql for sql in statements)


async def test_private_pilot_counts_link_confirmation_by_intake_not_contact(db):
    from app.models.payments import ActualFundingConfirmation
    labels = {"utm_source": "meta", "utm_medium": "paid_social", "utm_campaign": "ultraflex_retarget", "utm_content": "video_a"}
    started, _, profile = await add_file(db, profile_status="approved", intake_state={
        "experience_mode": "ultraflex_staged", "signup_attribution": labels,
    })
    submitted, _, funded_profile = await add_file(db, profile_status="closed_won", intake_state={
        "experience_mode": "ultraflex_staged", "signup_attribution": labels,
        "ultraflex_application": {"submitted_at": "2026-12-03T14:00:00Z"},
    })
    # Confirmation must be linked to the same file; superseded confirmation is not actual evidence.
    for existing_profile, version, superseded in ((profile, 1, datetime(2026,12,3,tzinfo=UTC)), (funded_profile, 1, None)):
        db.add(ActualFundingConfirmation(application_profile_id=existing_profile.id, version=version,
            actual_funding_date=date(2026,12,5), actual_funded_amount=25000, funding_party_name="Synthetic lender",
            confirmed_at=datetime(2026,12,5,tzinfo=UTC), superseded_at=superseded))
    await add_file(db, profile_status="closed_won", intake_state={
        "experience_mode": "ultraflex_staged", "signup_attribution": {**labels, "utm_content": "image_b"},
        "ultraflex_application": {"submitted_at": "2026-12-03T14:00:00Z"},
    })
    # Blueprint change type keeps its original state and labels; it isn't a submitted loan.
    await add_file(db, profile_status="screening", intake_state={
        "experience_mode": "application", "blueprint": {"converted_at": "2026-12-04T10:00:00Z"},
        "signup_attribution": {**labels, "utm_campaign": "underwriting_secrets", "utm_content": "earnings_gap"}
    })
    await add_file(db, profile_status="submitted", intake_state={
        "experience_mode": "application", "blueprint": {"converted_at": "2026-12-04T10:00:00Z"},
        "client_application_submitted_at": "2026-12-04T15:00:00Z",
        "signup_attribution": {**labels, "utm_campaign": "underwriting_secrets", "utm_content": "earnings_gap"}
    })
    bad_tagged, _, _ = await add_file(db, profile_status="closed_won", intake_state={
        "experience_mode": "ultraflex_staged", "signup_attribution": {**labels, "utm_content": "untrusted@example.com"}
    })
    old, _, _ = await add_file(db, intake_state={"experience_mode": "ultraflex_staged", "signup_attribution": labels})
    old.created_at = datetime(2026,11,3,tzinfo=UTC)
    await db.commit()
    async with client_for(db) as client:
        response = await client.get("/admin/ai-underwriter-leads/overview", params=PARAMS)
    assert response.status_code == 200, response.text
    report = {row["content"]: row for row in response.json()["paid_campaigns"]}
    assert set(report) == {"video_a", "image_b", "earnings_gap"}
    assert (report["video_a"]["application_starts"], report["video_a"]["application_submissions"], report["video_a"]["funding_confirmations"]) == (2, 1, 1)
    assert report["image_b"]["funding_confirmations"] == 0  # marked closed-won, no confirmation
    assert report["earnings_gap"]["playbook_signups"] == report["earnings_gap"]["playbook_converted"] == 2
    assert report["earnings_gap"]["application_submissions"] == 1
    assert "example.com" not in str(report) and "Synthetic lender" not in str(report)
    async with client_for(db, role=Role.CLIENT) as client:
        assert (await client.get("/admin/ai-underwriter-leads/overview", params=PARAMS)).status_code in {403, 401}
