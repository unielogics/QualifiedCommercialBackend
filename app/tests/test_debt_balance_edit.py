"""Exact-row balance saves publish new evidence without publishing draft edits."""

from copy import deepcopy
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import httpx
import pytest
from fastapi import FastAPI, HTTPException
from pydantic import ValidationError
from sqlalchemy import select

from app.db import get_db
from app.dealer_os.models import DealerDebt
from app.deps import get_current_user
from app.enums import Role
from app.models.application_profile import ApplicationProfile
from app.models.bucket import Bucket, BucketFile
from app.models.financial_form_version import (
    FinancialFormDraft,
    FinancialFormFamily,
    FinancialFormVersion,
)
from app.models.funding_opportunity import FundingOpportunityState
from app.models.public_underwriting_intake import PublicUnderwritingIntake
from app.models.user import User
from app.routers import buckets
from app.routers import debt_balance_edit as routes
from app.schemas.debt_balance_edit import DebtBalanceWrite
from app.services import debt_balance_dates
from app.services import debt_balance_edit as service
from app.services import financial_workspace as workspace
from app.services.financial_version_selection import accepted_debt_schedule_snapshot
from app.services.local_time import firm_today
from app.tests._sqlite_schema import sqlite_session, sqlite_template


@pytest.fixture(scope="module")
def template_database(tmp_path_factory):
    return sqlite_template(tmp_path_factory, "debt_balance_edit")


@pytest.fixture
async def db(template_database, tmp_path):
    async with sqlite_session(template_database, tmp_path) as session:
        yield session


@pytest.fixture
async def env(db, monkeypatch):
    from app.capital_partners.services import refresh
    from app.services import financial_publication

    bucket = Bucket(name="Example loan file")
    actor = User(role=Role.SUPER_ADMIN, name="Example Underwriter", email=f"{uuid4().hex}@example.com")
    db.add_all([bucket, actor])
    await db.flush()
    intake = PublicUnderwritingIntake(bucket_id=bucket.id, token_hash=uuid4().hex, full_name="Example Owner",
        email=f"{uuid4().hex}@example.com", business_name="Example Company", variant="mca_refinance_v1",
        status="reviewing", outcome_status="submitted", intake_state={})
    db.add(intake)
    await db.flush()
    profile = ApplicationProfile(primary_bucket_id=bucket.id, intake_id=intake.id, underwriting_status="in_underwriting")
    db.add(profile)
    await db.flush()
    first = DealerDebt(profile_id=profile.id, lender="Example Daily Advance", category="mca", origin="admin", status="active",
        balance=60000, original_amount=100000, factor_rate=1.4, monthly_payment=10500,
        payment_amount=500, payment_frequency="daily", count_in_dscr=True,
        balance_as_of=firm_today() - timedelta(days=14), originated_on=firm_today() - timedelta(days=150),
        payoff_amount=59000, evidence={"private_source": "preserve", "selected_payoff_date": "2026-11-20"})
    second = DealerDebt(profile_id=profile.id, lender="Example Term Loan", category="term_loan", origin="admin", status="active",
        balance=30000, original_amount=50000, rate=12, monthly_payment=1000, payment_amount=1000,
        payment_frequency="monthly", count_in_dscr=False, balance_as_of=firm_today() - timedelta(days=14))
    db.add_all([first, second])
    await db.flush()
    profile.financial_plan = {"retire": [f"row:{first.id}"], "note": "Unsaved working selections belong to the caller",
        "new_loan_amount": 100000, "new_loan_rate_pct": 12, "new_loan_term_months": 24,
        "updated_at": "2026-12-01T12:00:00+00:00"}
    await db.commit()
    monkeypatch.setattr(workspace, "_write_pdf", lambda *_: None)
    monkeypatch.setattr(workspace, "_render", lambda kind, body, facts: b"%PDF-1.7\n" + workspace.body_hash(body).encode())
    monkeypatch.setattr(buckets, "_bucket_storage_config", lambda: ("example", "example", "example"))
    monkeypatch.setattr(financial_publication, "refresh_advisory_projections", AsyncMock())
    monkeypatch.setattr(refresh, "after_saved_source", AsyncMock())
    return SimpleNamespace(profile=profile, actor=actor, first=first, second=second, bucket=bucket)


async def _payload(db, env, **changes):
    shown = await service.read(db, env.profile, env.first.id)
    return DebtBalanceWrite(**{"balance": 55000, "balance_as_of": firm_today().isoformat(),
        "expected_balance": shown["balance"], "expected_balance_as_of": shown["balance_as_of"],
        "expected_source_digest": shown["source_digest"], "expected_version_id": shown["current_version_id"],
        "expected_draft_revision": shown["draft_revision"], "idempotency_key": uuid4(), **changes})


async def _publish(db, env):
    family, draft = await workspace.resolve_family(db, env.profile, kind="debt_schedule", actor=env.actor)
    result = await workspace.publish_version(db, env.profile, kind="debt_schedule", family_id=family.id,
        expected_revision=draft.revision, base_version_id=draft.base_version_id,
        idempotency_key=f"fixture:{uuid4()}", actor=env.actor)
    await db.commit()
    return await db.get(FinancialFormVersion, UUID(result["saved_version"]["id"]))


async def test_read_never_materializes_a_workspace_or_financial_version(db, env):
    result = await service.read(db, env.profile, env.first.id)
    assert result["can_edit"] and result["balance"] == 60000 and result["family_id"] is None
    assert result["currency"] == "USD"  # legacy first-party DealerDebt fields use the registered USD worksheet
    assert result["estimated_payoff_low"] < result["estimated_payoff_high"] == 60000
    assert result["earliest"] == env.first.originated_on and result["today"] == firm_today()
    assert list((await db.execute(select(FinancialFormFamily))).scalars()) == []
    assert list((await db.execute(select(FinancialFormVersion))).scalars()) == []


@pytest.mark.parametrize("reason", ["revolving", "delinquent", "needs_rate", "future_date"])
async def test_unsupported_estimates_never_become_range_bounds(db, env, reason):
    if reason == "revolving":
        env.first.category = "line_of_credit"
    elif reason == "delinquent":
        env.first.payment_status = "delinquent"
    elif reason == "needs_rate":
        env.first.category, env.first.factor_rate, env.first.rate = "term_loan", None, None
        env.first.payment_frequency, env.first.payment_amount = "monthly", 10500
    else:
        env.first.balance_as_of = firm_today() + timedelta(days=1)
    await db.commit()
    result = await service.read(db, env.profile, env.first.id)
    assert result["estimated_payoff_low"] is None and result["estimated_payoff_high"] is None
    assert result["estimate"]


async def test_legacy_balance_save_creates_accepted_version_preserves_other_rows_quotes_and_plan(db, env):
    original_plan, other_balance, payoff = deepcopy(env.profile.financial_plan), env.second.balance, env.first.payoff_amount
    saved = await service.save(db, env.profile, env.first.id, await _payload(db, env), env.actor)
    accepted = await accepted_debt_schedule_snapshot(db, env.profile.id)
    assert saved["saved_version_id"] == accepted.id and saved["version_number"] == 1
    assert env.first.balance == 55000 and env.first.balance_as_of == firm_today()
    assert env.second.balance == other_balance and env.first.payoff_amount == payoff
    assert env.first.evidence["private_source"] == "preserve"
    assert env.profile.financial_plan == original_plan
    row = next(row for row in saved["cockpit"]["debt"]["rows"] if row["id"] == str(env.first.id))
    assert row["balance"] == 55000 and row["balance_as_of"] == firm_today().isoformat()
    assert row["payoff_amount"] == payoff
    queue = await db.get(FundingOpportunityState, env.profile.id)
    assert queue is not None and queue.state == "pending"
    assert saved["cockpit"]["debt"]["outlook"] is not None
    assert (await service.read(db, env.profile, env.first.id))["currency"] == "USD"


async def test_accepted_save_retains_previous_immutable_version_and_pdf(db, env):
    previous = await _publish(db, env)
    old_body, old_facts, old_hash, old_pdf = deepcopy(previous.body), deepcopy(previous.key_facts), previous.body_sha256, previous.pdf_file_id
    old_file = await db.get(BucketFile, old_pdf)
    old_key, old_content = old_file.s3_key, old_file.content_hash
    saved = await service.save(db, env.profile, env.first.id, await _payload(db, env), env.actor)
    assert saved["saved_version_id"] != previous.id and saved["version_number"] == previous.version_number + 1
    await db.refresh(previous)
    await db.refresh(old_file)
    assert (previous.body, previous.key_facts, previous.body_sha256, previous.pdf_file_id) == (old_body, old_facts, old_hash, old_pdf)
    assert (old_file.s3_key, old_file.content_hash) == (old_key, old_content)
    current = await accepted_debt_schedule_snapshot(db, env.profile.id)
    before_other = next(row for row in old_body["debts"] if row["id"] == str(env.second.id))
    after_other = next(row for row in current.body["debts"] if row["id"] == str(env.second.id))
    assert before_other == after_other
    assert current.parent_version_id == previous.id


@pytest.mark.parametrize("currency", ["EUR", None])
async def test_balance_save_preserves_imported_currency_even_if_only_original_facts_named_it(db, env, currency):
    previous = await _publish(db, env)
    previous.source, previous.status = "original", "original"
    previous.key_facts = {**previous.key_facts, "currency": currency}
    await db.commit()
    assert (await service.read(db, env.profile, env.first.id))["currency"] == currency
    await service.save(db, env.profile, env.first.id, await _payload(db, env), env.actor)
    current = await accepted_debt_schedule_snapshot(db, env.profile.id)
    assert (await service.read(db, env.profile, env.first.id))["currency"] == currency
    if currency:
        assert current.body["currency"] == currency
    else:
        assert current.body["currency_confirmation"] == "unconfirmed"


async def test_conflicting_accepted_currencies_require_full_schedule_review(db, env):
    previous = await _publish(db, env)
    # Seed a pre-existing inconsistent receipt; the balance API must not fix
    # its provenance by turning mixed amounts into a fresh native worksheet.
    mixed = deepcopy(previous.body)
    mixed["currency"] = "USD"
    mixed["debts"][0]["currency"] = "EUR"
    previous.body, previous.body_sha256 = mixed, workspace.body_hash(mixed)
    draft = await db.get(FinancialFormDraft, previous.family_id)
    draft.body = deepcopy(mixed)
    await db.commit()
    shown = await service.read(db, env.profile, env.first.id)
    assert not shown["can_edit"] and "currenc" in shown["unavailable_reason"]
    with pytest.raises(HTTPException) as error:
        await service.save(db, env.profile, env.first.id, await _payload(db, env), env.actor)
    assert error.value.status_code == 409
    assert len((await db.execute(select(FinancialFormVersion))).scalars().all()) == 1


@pytest.mark.parametrize("currency", ["EUR", None, "USD"])
def test_full_debt_schedule_html_and_workspace_export_preserve_currency(monkeypatch, currency):
    from app.services import dealer_forms_pdf

    rows = [{"id": str(uuid4()), "lender": "Example Lender", "debt_type": "term_loan", "original_amount": 15000,
        "balance": 10000, "monthly_payment": 1000, "payment_amount": 1000, "payment_frequency": "monthly"}]
    for arguments in ({"rows": rows}, {"debts": [("Example Lender", 10000, 1000)]}):
        rendered = dealer_forms_pdf.build_debt_schedule_html(business_name="Example Company", total_balance=10000,
            total_monthly=1000, currency=currency, **arguments)
        assert "Business Debt Schedule" in rendered and "Example Lender" in rendered
        assert 'alt="Qualified Commercial logo"' in rendered and "data:image/png;base64," in rendered
        assert "<strong>Qualified Commercial</strong>" in rendered and "display: table-header-group" in rendered
        assert '<meta charset="utf-8">' in rendered
        assert rendered.count("<table") == 1  # ordinary body rows remain splittable by the native print engine
        assert "10,000.00" in rendered and "1,000.00" in rendered
        if currency == "USD":
            assert "$10,000.00" in rendered and "Currency: USD" in rendered
        elif currency:
            assert f"{currency} 10,000.00" in rendered and f"Currency: {currency}" in rendered and "$" not in rendered
        else:
            assert "Currency not confirmed" in rendered and "$" not in rendered
    # Exercise the complete workspace export path, not just the number helper.
    monkeypatch.setattr(dealer_forms_pdf, "render_debt_schedule_pdf",
        lambda **kwargs: dealer_forms_pdf.build_debt_schedule_html(**kwargs).encode())
    body = workspace.validate_body("debt_schedule", {"debts": rows,
        **({"currency": currency} if currency else {"currency_confirmation": "unconfirmed"})})
    exported = workspace._render("debt_schedule", body, workspace.facts_for_body("debt_schedule", body)).decode()
    assert ("$10,000.00" in exported) is (currency == "USD")
    assert (f"{currency} 10,000.00" in exported) if currency and currency != "USD" else True
    if currency is None:
        assert "Currency not confirmed" in exported


async def test_exact_retry_is_idempotent_and_changed_request_conflicts(db, env):
    payload = await _payload(db, env)
    first = await service.save(db, env.profile, env.first.id, payload, env.actor)
    again = await service.save(db, env.profile, env.first.id, payload, env.actor)
    assert again["replayed"] and again["saved_version_id"] == first["saved_version_id"]
    assert len((await db.execute(select(FinancialFormVersion))).scalars().all()) == 1
    with pytest.raises(HTTPException) as error:
        await service.save(db, env.profile, env.first.id, payload.model_copy(update={"balance": Decimal("54000")}), env.actor)
    assert error.value.status_code == 409


@pytest.mark.parametrize("changed", ["balance", "date", "digest", "version", "revision"])
async def test_stale_editor_cannot_overwrite_newer_financial_state(db, env, changed):
    await _publish(db, env)
    patch = {"balance": {"expected_balance": 1}, "date": {"expected_balance_as_of": date(2020, 1, 1)},
        "digest": {"expected_source_digest": "0" * 64}, "version": {"expected_version_id": uuid4()},
        "revision": {"expected_draft_revision": 100}}[changed]
    payload = await _payload(db, env, **patch)
    with pytest.raises(HTTPException) as error:
        await service.save(db, env.profile, env.first.id, payload, env.actor)
    assert error.value.status_code == 409 and env.first.balance == 60000
    assert len((await db.execute(select(FinancialFormVersion))).scalars().all()) == 1


async def test_dirty_draft_remains_untouched_and_cannot_be_published_by_row_save(db, env):
    previous = await _publish(db, env)
    payload = await _payload(db, env)
    draft = await db.get(FinancialFormDraft, previous.family_id)
    pending = deepcopy(draft.body)
    pending["debts"][1]["balance"] = "12345"
    draft.body, draft.revision = pending, draft.revision + 1
    await db.commit()
    assert not (await service.read(db, env.profile, env.first.id))["can_edit"]
    with pytest.raises(HTTPException) as error:
        await service.save(db, env.profile, env.first.id, payload, env.actor)
    assert error.value.status_code == 409
    assert draft.body == pending and env.second.balance == 30000 and env.first.balance == 60000
    assert (await accepted_debt_schedule_snapshot(db, env.profile.id)).id == previous.id


@pytest.mark.parametrize("state", ["paid_off", "dismissed", "duplicate", "ai_draft", "incomplete", "archived"])
async def test_unreviewed_closed_or_incomplete_sources_cannot_edit(db, env, state):
    if state in {"paid_off", "dismissed", "duplicate"}:
        env.first.status = state
    elif state == "ai_draft":
        env.first.origin = state
    elif state == "incomplete":
        env.second.monthly_payment = None
        env.second.payment_amount = None
    else:
        env.bucket.archived_at = datetime.now(UTC)
    await db.commit()
    shown = await service.read(db, env.profile, env.first.id)
    assert not shown["can_edit"] and shown["unavailable_reason"]
    with pytest.raises(HTTPException) as error:
        await service.save(db, env.profile, env.first.id, await _payload(db, env), env.actor)
    assert error.value.status_code == 409


@pytest.mark.parametrize("day", [lambda env: firm_today() + timedelta(days=1),
    lambda env: firm_today() - timedelta(days=4000), lambda env: env.first.originated_on - timedelta(days=1)])
async def test_balance_day_is_real_current_and_not_before_origination(db, env, day):
    with pytest.raises(HTTPException) as error:
        await service.save(db, env.profile, env.first.id, await _payload(db, env, balance_as_of=day(env)), env.actor)
    assert error.value.status_code == 422


@pytest.mark.parametrize("amount", [-1, "NaN", "Infinity", 1000000001, "1.001"])
async def test_balance_amount_requires_finite_nonnegative_cents(db, env, amount):
    with pytest.raises(ValidationError):
        await _payload(db, env, balance=amount)


@pytest.mark.parametrize("failure", ["storage", "commit"])
async def test_failed_pdf_storage_rolls_back_staged_balance_and_version(db, env, monkeypatch, failure):
    previous = await _publish(db, env)
    previous_id, profile_id, family_id, previous_hash = previous.id, env.profile.id, previous.family_id, previous.body_sha256
    payload = await _payload(db, env)
    if failure == "storage":
        monkeypatch.setattr(workspace, "_write_pdf", lambda *_: (_ for _ in ()).throw(RuntimeError("fictional storage error")))
    else:
        monkeypatch.setattr(db, "commit", AsyncMock(side_effect=RuntimeError("fictional commit failure")))
    with pytest.raises((HTTPException, RuntimeError)) as error:
        await service.save(db, env.profile, env.first.id, payload, env.actor)
    if failure == "storage":
        assert error.value.status_code == 502
    await db.refresh(env.first)
    assert env.first.balance == 60000
    assert (await accepted_debt_schedule_snapshot(db, profile_id)).id == previous_id
    draft = await db.get(FinancialFormDraft, family_id)
    assert workspace.body_hash(draft.body) == previous_hash


async def test_explicit_date_correction_changes_estimate_without_rewriting_saved_version(db, env):
    from app.services.financial_cockpit import load_cockpit

    saved = await service.save(db, env.profile, env.first.id, await _payload(db, env), env.actor)
    version = await db.get(FinancialFormVersion, saved["saved_version_id"])
    immutable_body = deepcopy(version.body)
    prior = await service.read(db, env.profile, env.first.id)
    corrected = firm_today() - timedelta(days=10)
    await debt_balance_dates.apply(db, env.profile, env.actor, [(env.first.id, corrected)])
    await db.commit()
    current = await service.read(db, env.profile, env.first.id)
    cockpit = await load_cockpit(db, env.profile)
    row = next(row for row in cockpit["debt"]["rows"] if row["id"] == str(env.first.id))
    assert row["balance_as_of"] == corrected.isoformat() and current["balance_as_of"] == corrected
    assert current["estimated_payoff_low"] < prior["estimated_payoff_low"]
    assert current["source_digest"] != prior["source_digest"]
    await db.refresh(version)
    assert version.body == immutable_body


@pytest.mark.parametrize("change", ["balance", "day", "source"])
def test_desk_date_overlay_requires_matching_balance_day_and_provenance(change):
    from app.services.financial_cockpit import stated_on

    raw = {"balance": 100, "balance_as_of": "2026-11-01"}
    stored = {"balance": 100, "balance_as_of": date(2026, 11, 20),
        "evidence": {"balance_dated": {"on": "2026-11-20", "source": "desk"}}}
    assert stated_on(raw, stored, "2026-12-01") == stored["balance_as_of"]
    if change == "balance":
        raw["balance"] = 101
    elif change == "day":
        stored["evidence"]["balance_dated"]["on"] = "2026-11-19"
    else:
        stored["evidence"]["balance_dated"]["source"] = "document"
    assert stated_on(raw, stored, "2026-12-01") == raw["balance_as_of"]


@pytest.mark.parametrize("role", [Role.CLIENT, Role.BROKER, Role.CAPITAL_PARTNER, Role.FIELD_REP])
async def test_row_balance_endpoints_reject_non_underwriting_roles(db, env, role):
    payload = await _payload(db, env)
    env.actor.role = role
    app = FastAPI()
    app.include_router(routes.router)

    async def session():
        yield db

    app.dependency_overrides[get_db] = session
    app.dependency_overrides[get_current_user] = lambda: env.actor
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        url = f"/application-profiles/{env.profile.id}/debt-schedule/rows/{env.first.id}/balance"
        assert (await client.get(url)).status_code == 403
        assert (await client.patch(url, json=payload.model_dump(mode="json"))).status_code == 403


async def test_exact_row_scope_and_narrow_payload(db, env):
    with pytest.raises(HTTPException) as error:
        await service.read(db, env.profile, uuid4())
    assert error.value.status_code == 404
    payload = (await _payload(db, env)).model_dump(mode="json")
    with pytest.raises(ValidationError):
        DebtBalanceWrite.model_validate({**payload, "monthly_payment": 0, "retire": []})


async def test_staff_http_balance_save_returns_current_cockpit_and_version_receipt(db, env):
    app = FastAPI()
    app.include_router(routes.router)

    async def session():
        yield db

    app.dependency_overrides[get_db] = session
    env.actor.role = Role.LOAN_EXEC
    app.dependency_overrides[get_current_user] = lambda: env.actor
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        url = f"/application-profiles/{env.profile.id}/debt-schedule/rows/{env.first.id}/balance"
        shown = await client.get(url)
        assert shown.status_code == 200 and "currency" in shown.json()
        response = await client.patch(url, json=(await _payload(db, env)).model_dump(mode="json"))
        assert response.status_code == 200
        result = response.json()
        assert result["saved_version_id"] and result["version_number"] == 1
        assert result["balance"] == 55000 and result["balance_as_of"] == firm_today().isoformat()
        assert result["cockpit"]["profile_id"] == str(env.profile.id)
