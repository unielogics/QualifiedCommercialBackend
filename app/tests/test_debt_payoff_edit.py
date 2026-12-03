"""Reviewed closing amounts remain distinct from balances and payment estimates."""
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from io import BytesIO
from uuid import UUID, uuid4

import httpx
import pytest
from fastapi import FastAPI, HTTPException
from pydantic import ValidationError
from sqlalchemy import select

from app.db import get_db
from app.deps import get_current_user
from app.enums import Role
from app.models.bucket import Bucket, BucketFile
from app.models.financial_form_version import (
    FinancialFormDraft,
    FinancialFormFamily,
    FinancialFormVersion,
)
from app.routers import debt_payoff_edit as routes
from app.schemas.debt_payoff_edit import DebtPayoffWrite
from app.services import closing_debts, dealer_forms_pdf, debt_balance_edit
from app.services import debt_payoff_edit as service
from app.services import financial_debt_actions as actions
from app.services import financial_workspace as workspace
from app.services.financial_version_selection import accepted_debt_schedule_snapshot
from app.services.local_time import firm_today
from app.tests import test_debt_balance_edit as fixtures

template_database = fixtures.template_database
db = fixtures.db
env = fixtures.env
NATIVE_RENDER = workspace._render


async def payload(db, env, **changes):
    shown = await service.read(db, env.profile, env.first.id)
    return DebtPayoffWrite(**{"payoff_amount": "54567.89", "quoted_on": firm_today(),
        "good_through": firm_today() + timedelta(days=7), "note": "PRIVATE STAFF NOTE",
        "expected_payoff_amount": shown["payoff_amount"], "expected_source_digest": shown["source_digest"],
        "expected_version_id": shown["current_version_id"], "expected_draft_revision": shown["draft_revision"],
        "idempotency_key": uuid4(), **changes})


async def pdf(db, env, **changes):
    identity = uuid4()
    file = BucketFile(id=identity, bucket_id=env.bucket.id, document_family_id=identity,
        document_version_number=1, document_version_status="current", is_current_document_version=True,
        file_name="Example lender payoff.pdf", content_type="application/pdf", status="uploaded", size_bytes=1000,
        content_hash="a" * 64, s3_key=f"example/{identity}.pdf", source_kind="internal_upload", **changes)
    db.add(file)
    await db.commit()
    return file


async def test_manual_payoff_is_authoritative_and_preserves_balance_estimate_payments_and_plan(db, env):
    before = await debt_balance_edit.read(db, env.profile, env.first.id)
    plan, monthly, other = deepcopy(env.profile.financial_plan), env.first.monthly_payment, env.second.balance
    saved = await service.save(db, env.profile, env.first.id, await payload(db, env), env.actor)
    after = await debt_balance_edit.read(db, env.profile, env.first.id)
    assert after["balance"] == before["balance"] and after["balance_as_of"] == before["balance_as_of"]
    assert after["estimate"] == before["estimate"]
    assert env.first.monthly_payment == monthly and env.second.balance == other and env.profile.financial_plan == plan
    row = next(row for row in saved["cockpit"]["debt"]["rows"] if row["id"] == str(env.first.id))
    assert row["payoff_amount"] == 54567.89 and not row["payoff_requires_review"]
    assert saved["cockpit"]["plan"]["evaluation"]["payoff_total"] == 54567.89
    closing = await closing_debts.snapshot_payoffs(db, env.profile, [f"row:{env.first.id}"])
    assert closing[0]["amount"] == "54567.89" and closing[0]["basis"] == "payoff_amount"
    assert closing[0]["payoff_file_id"] is None and closing[0]["payoff_date"] == firm_today().isoformat()
    assert (await service.read(db, env.profile, env.first.id))["payoff_source"] == "manual"


async def test_manual_change_retains_older_version_and_payoff_evidence_history(db, env):
    source = await pdf(db, env)
    first = await service.save(db, env.profile, env.first.id, await payload(db, env, source_file_id=source.id), env.actor)
    old = await db.get(FinancialFormVersion, first["saved_version_id"])
    body, key, balance = deepcopy(old.body), source.s3_key, env.first.balance
    second = await service.save(db, env.profile, env.first.id, await payload(db, env, payoff_amount="53000"), env.actor)
    assert second["version_number"] == first["version_number"] + 1 and old.body == body
    assert source.s3_key == key and env.first.balance == balance
    current = await accepted_debt_schedule_snapshot(db, env.profile.id)
    raw = next(row for row in current.body["debts"] if row["id"] == str(env.first.id))
    assert raw["evidence_links"][0]["is_current"] is False
    assert raw["evidence"][actions.PAYOFF_REVIEW_KEY]["kind"] == "manual"
    source.deleted_at = datetime.now(UTC)
    await db.commit()
    assert str(env.first.id) not in await actions.superseded_payoff_debt_ids(db, env.profile.id)


async def test_clear_never_reinstates_old_quote_or_marks_debt_paid(db, env):
    source = await pdf(db, env)
    await service.save(db, env.profile, env.first.id, await payload(db, env, source_file_id=source.id), env.actor)
    source.deleted_at = datetime.now(UTC)
    await db.commit()
    cleared = await service.save(db, env.profile, env.first.id,
        await payload(db, env, payoff_amount=None, quoted_on=None, good_through=None), env.actor)
    assert cleared["payoff_amount"] is None and env.first.payoff_amount is None
    assert env.first.status == "active" and env.first.balance == 60000
    shown = await service.read(db, env.profile, env.first.id)
    assert shown["payoff_amount"] is None and shown["usable_payoff_amount"] is None and not shown["payoff_requires_review"]
    current = await accepted_debt_schedule_snapshot(db, env.profile.id)
    raw = next(row for row in current.body["debts"] if row["id"] == str(env.first.id))
    assert not any(link["is_current"] for link in raw["evidence_links"])


async def test_expired_quote_is_recorded_but_not_used_in_plan_or_closing(db, env):
    saved = await service.save(db, env.profile, env.first.id,
        await payload(db, env, quoted_on=firm_today() - timedelta(days=10), good_through=firm_today() - timedelta(days=1)), env.actor)
    shown = await service.read(db, env.profile, env.first.id)
    assert shown["payoff_amount"] == 54567.89 and shown["usable_payoff_amount"] is None
    assert shown["payoff_requires_review"] and "good-through" in shown["payoff_review_reason"]
    row = next(row for row in saved["cockpit"]["debt"]["rows"] if row["id"] == str(env.first.id))
    assert row["payoff_amount"] is None and row["published_payoff_amount"] == 54567.89
    assert row["payoff_requires_review"] and saved["cockpit"]["plan"]["evaluation"]["payoff_unknown"] == 1
    with pytest.raises(HTTPException) as error:
        await closing_debts.snapshot_payoffs(db, env.profile, [f"row:{env.first.id}"])
    assert error.value.status_code == 409


async def test_zero_payoff_is_explicit_but_not_a_paid_status_or_valid_closing(db, env):
    saved = await service.save(db, env.profile, env.first.id, await payload(db, env, payoff_amount="0"), env.actor)
    assert saved["payoff_amount"] == 0 and env.first.payoff_amount == 0
    assert env.first.status == "active" and env.first.balance == 60000
    assert (await service.read(db, env.profile, env.first.id))["usable_payoff_amount"] == 0
    with pytest.raises(HTTPException) as error:
        await closing_debts.snapshot_payoffs(db, env.profile, [f"row:{env.first.id}"])
    assert error.value.status_code == 409 and "positive payoff" in str(error.value.detail)


async def test_good_through_is_inclusive_and_rechecks_after_date_advances(db, env, monkeypatch):
    today = firm_today()
    await service.save(db, env.profile, env.first.id, await payload(db, env, good_through=today), env.actor)
    assert str(env.first.id) not in await actions.superseded_payoff_debt_ids(db, env.profile.id)
    monkeypatch.setattr("app.services.local_time.firm_today", lambda *_: today + timedelta(days=1))
    assert str(env.first.id) in await actions.superseded_payoff_debt_ids(db, env.profile.id)


@pytest.mark.parametrize("change", ["replaced", "deleted", "hash", "moved"])
async def test_pdf_backed_quote_requires_review_after_source_changes(db, env, change):
    source = await pdf(db, env)
    await service.save(db, env.profile, env.first.id, await payload(db, env, source_file_id=source.id), env.actor)
    if change == "replaced":
        source.document_version_status = "superseded"
    elif change == "deleted":
        source.deleted_at = datetime.now(UTC)
    elif change == "hash":
        source.content_hash = "b" * 64
    else:
        other = Bucket(name="Another file")
        db.add(other)
        await db.flush()
        source.bucket_id = other.id
    await db.commit()
    shown = await service.read(db, env.profile, env.first.id)
    assert shown["payoff_requires_review"] and shown["usable_payoff_amount"] is None
    with pytest.raises(HTTPException):
        await closing_debts.snapshot_payoffs(db, env.profile, [f"row:{env.first.id}"])


@pytest.mark.parametrize("kind", ["foreign", "generated", "native", "non_pdf", "rejected"])
async def test_candidate_and_save_only_allow_independent_current_bucket_pdfs(db, env, kind):
    source = await pdf(db, env)
    if kind == "foreign":
        other = Bucket(name="Unrelated source bucket")
        db.add(other)
        await db.flush()
        source.bucket_id = other.id
    elif kind == "generated":
        source.source_kind, source.source_detail = "generated", "package_readiness:coverage_plan:v1"
    elif kind == "native":
        source.source_kind, source.source_detail = "drafted_form", "financial_version:example"
    elif kind == "non_pdf":
        source.content_type = "image/png"
    else:
        source.document_version_status = "rejected"
    await db.commit()
    shown = await service.read(db, env.profile, env.first.id)
    assert source.id not in {item["id"] for item in shown["source_files"]}
    with pytest.raises(HTTPException) as error:
        await service.save(db, env.profile, env.first.id, await payload(db, env, source_file_id=source.id), env.actor)
    assert error.value.status_code in {404, 409}


async def test_retry_is_exact_and_stale_payoff_draft_cannot_overwrite(db, env):
    request = await payload(db, env)
    saved = await service.save(db, env.profile, env.first.id, request, env.actor)
    again = await service.save(db, env.profile, env.first.id, request, env.actor)
    assert again["replayed"] and again["saved_version_id"] == saved["saved_version_id"]
    with pytest.raises(HTTPException) as error:
        await service.save(db, env.profile, env.first.id, request.model_copy(update={"payoff_amount": Decimal("53000")}), env.actor)
    assert error.value.status_code == 409
    with pytest.raises(HTTPException):
        await service.save(db, env.profile, env.first.id, request.model_copy(update={"idempotency_key": uuid4()}), env.actor)
    assert len((await db.execute(select(FinancialFormVersion))).scalars().all()) == 1


async def test_dirty_schedule_and_paid_history_remain_read_only(db, env):
    version = await fixtures._publish(db, env)
    draft = await db.get(FinancialFormDraft, version.family_id)
    draft.body = {**draft.body, "business_name": "Pending separate edit"}
    draft.revision += 1
    await db.commit()
    shown = await service.read(db, env.profile, env.first.id)
    assert not shown["can_edit"]
    with pytest.raises(HTTPException):
        await service.save(db, env.profile, env.first.id, await payload(db, env), env.actor)
    assert env.first.payoff_amount == 59000


@pytest.mark.parametrize("amount", [-1, "NaN", "Infinity", "1.001", 1000000001])
async def test_amounts_are_positive_cents_or_explicitly_cleared(db, env, amount):
    with pytest.raises(ValidationError):
        await payload(db, env, payoff_amount=amount)


async def test_native_pdf_adds_amount_dates_basis_without_staff_note_or_actor(db, env, monkeypatch):
    saved = await service.save(db, env.profile, env.first.id, await payload(db, env), env.actor)
    version = await db.get(FinancialFormVersion, saved["saved_version_id"])
    monkeypatch.setattr(dealer_forms_pdf, "render_debt_schedule_pdf",
        lambda **kwargs: dealer_forms_pdf.build_debt_schedule_html(**kwargs).encode())
    rendered = NATIVE_RENDER("debt_schedule", version.body, version.key_facts).decode()
    assert "Manual closing payoff" in rendered and "$54,567.89" in rendered
    assert "Good through" in rendered and "As of" in rendered
    assert "PRIVATE STAFF NOTE" not in rendered and env.actor.email not in rendered and env.actor.name not in rendered
    assert "$60,000.00" in rendered and "Qualified Commercial" in rendered


async def test_expired_native_quote_is_labelled_needs_review(db, env, monkeypatch):
    saved = await service.save(db, env.profile, env.first.id, await payload(db, env,
        quoted_on=firm_today() - timedelta(days=10), good_through=firm_today() - timedelta(days=1)), env.actor)
    version = await db.get(FinancialFormVersion, saved["saved_version_id"])
    monkeypatch.setattr(dealer_forms_pdf, "render_debt_schedule_pdf",
        lambda **kwargs: dealer_forms_pdf.build_debt_schedule_html(**kwargs).encode())
    rendered = NATIVE_RENDER("debt_schedule", version.body, version.key_facts).decode()
    assert "Manual closing payoff (needs review)" in rendered and "$54,567.89" in rendered
    assert "PRIVATE STAFF NOTE" not in rendered


async def test_client_package_includes_safe_quote_basis_dates_without_private_audit(db, env):
    import json

    from pypdf import PdfReader

    from app.services.coverage_plan_pdf import render_coverage_plan_pdf
    from app.services.coverage_plan_snapshot import build_snapshot

    saved = await service.save(db, env.profile, env.first.id, await payload(db, env), env.actor)
    snapshot = build_snapshot(saved["cockpit"], business_name="Example Company", generated_at=datetime.now(UTC))
    row = snapshot["obligations"]["retired"][0]
    assert row["payoff"] == 54567.89
    assert row["payoff_quote"] == {"kind": "manual", "quoted_on": firm_today().isoformat(),
        "good_through": (firm_today() + timedelta(days=7)).isoformat()}
    assert "PRIVATE STAFF NOTE" not in json.dumps(snapshot) and env.actor.email not in json.dumps(snapshot)
    raw = render_coverage_plan_pdf(snapshot)
    text = " ".join(page.extract_text() for page in PdfReader(BytesIO(raw)).pages)
    assert "Staff-entered quote" in text and "Good through" in text and "54,567.89" in text
    assert "PRIVATE STAFF NOTE" not in text and env.actor.name not in text


@pytest.mark.parametrize("attack", ["remove", "forge", "amount", "restore"])
async def test_generic_workspace_cannot_forge_or_remove_review_authority(db, env, attack):
    first = await service.save(db, env.profile, env.first.id, await payload(db, env), env.actor)
    old = await db.get(FinancialFormVersion, first["saved_version_id"])
    await service.save(db, env.profile, env.first.id, await payload(db, env,
        quoted_on=firm_today() - timedelta(days=10), good_through=firm_today() - timedelta(days=1)), env.actor)
    current = await accepted_debt_schedule_snapshot(db, env.profile.id)
    draft = await db.get(FinancialFormDraft, current.family_id)
    protected = deepcopy(draft.body["debts"][0]["evidence"][actions.PAYOFF_REVIEW_KEY])
    body = deepcopy(draft.body)
    row = body["debts"][0]
    if attack == "remove":
        row["evidence"].pop(actions.PAYOFF_REVIEW_KEY)
    elif attack == "forge":
        row["evidence"][actions.PAYOFF_REVIEW_KEY] = {**protected, "good_through": (firm_today() + timedelta(days=30)).isoformat()}
    elif attack == "amount":
        row["payoff_amount"] = "12345"
        row["evidence"][actions.PAYOFF_REVIEW_KEY] = {"kind": "manual", "amount": 12345}
    if attack == "restore":
        await workspace.restore_version(db, env.profile, old.id, expected_revision=draft.revision, actor=env.actor)
    else:
        await workspace.stage_draft(db, env.profile, await db.get(FinancialFormFamily, current.family_id), draft, body, actor=env.actor)
    assert draft.body["debts"][0]["evidence"][actions.PAYOFF_REVIEW_KEY] == protected
    assert actions.manual_payoff_review_reason(draft.body["debts"][0])
    await workspace.publish_version(db, env.profile, kind="debt_schedule", family_id=current.family_id,
        expected_revision=draft.revision, base_version_id=draft.base_version_id,
        idempotency_key=f"generic:{uuid4()}", actor=env.actor)
    assert str(env.first.id) in await actions.superseded_payoff_debt_ids(db, env.profile.id)
    with pytest.raises(HTTPException):
        await closing_debts.snapshot_payoffs(db, env.profile, [f"row:{env.first.id}"])


async def test_generic_new_payoff_cannot_self_authorize_using_injected_review(db, env):
    old = await fixtures._publish(db, env)
    family = await db.get(FinancialFormFamily, old.family_id)
    draft = await db.get(FinancialFormDraft, old.family_id)
    body = deepcopy(draft.body)
    raw = body["debts"][0]
    raw["payoff_amount"] = "50000"
    raw["evidence"] = {actions.PAYOFF_REVIEW_KEY: {"kind": "manual", "amount": 50000}}
    await workspace.stage_draft(db, env.profile, family, draft, body, actor=env.actor)
    assert draft.body["debts"][0]["evidence"][actions.PAYOFF_REVIEW_KEY]["kind"] == "unreviewed"
    assert actions.manual_payoff_review_reason(draft.body["debts"][0])


async def test_explicit_document_selection_can_replace_manual_review_then_publish(db, env):
    from app.routers.financial_workspace_debts import reconcile_debt
    from app.schemas.financial_debt_actions import FinancialDebtAction

    source = await pdf(db, env)
    await service.save(db, env.profile, env.first.id, await payload(db, env,
        quoted_on=firm_today() - timedelta(days=10), good_through=firm_today() - timedelta(days=1)), env.actor)
    snapshot = await workspace.load_workspace(db, env.profile, kind="debt_schedule", actor=env.actor)
    linked = await reconcile_debt(env.profile.id, FinancialDebtAction(expected_revision=snapshot["draft"]["revision"],
        op="link_document", row_id=env.first.id, file_id=source.id, role="payoff"), env.actor, db)
    selected = await reconcile_debt(env.profile.id, FinancialDebtAction(expected_revision=linked["draft"]["revision"],
        op="select_payoff", row_id=env.first.id, file_id=source.id, role="payoff", payoff_amount=Decimal("53000"),
        payoff_date=firm_today()), env.actor, db)
    saved = await workspace.publish_version(db, env.profile, kind="debt_schedule",
        expected_revision=selected["draft"]["revision"], base_version_id=UUID(selected["draft"]["base_version_id"]),
        idempotency_key=f"selected:{uuid4()}", actor=env.actor)
    assert saved["saved_version"] and str(env.first.id) not in await actions.superseded_payoff_debt_ids(db, env.profile.id)
    assert (await closing_debts.snapshot_payoffs(db, env.profile, [f"row:{env.first.id}"]))[0]["amount"] == "53000.00"


@pytest.mark.parametrize("bad_review", ["invalid", {"kind": "pdf", "amount": 59000, "source_file_id": "not-a-uuid"}])
async def test_malformed_historical_review_is_readable_blocked_and_correctable(db, env, bad_review):
    old = await fixtures._publish(db, env)
    body = deepcopy(old.body)
    body["debts"][0]["evidence"] = {actions.PAYOFF_REVIEW_KEY: bad_review}
    old.body, old.body_sha256 = body, workspace.body_hash(body)
    draft = await db.get(FinancialFormDraft, old.family_id)
    draft.body = deepcopy(body)
    await db.commit()
    shown = await service.read(db, env.profile, env.first.id)
    assert shown["payoff_requires_review"] and shown["source_file_id"] is None and shown["can_edit"]
    saved = await service.save(db, env.profile, env.first.id, await payload(db, env), env.actor)
    assert saved["payoff_amount"] == 54567.89
    assert not (await service.read(db, env.profile, env.first.id))["payoff_requires_review"]


@pytest.mark.parametrize("role", [Role.CLIENT, Role.CAPITAL_PARTNER, Role.BROKER])
async def test_http_role_gate_rejects_external_users(db, env, role):
    request = await payload(db, env)
    app = FastAPI()
    app.include_router(routes.router)

    async def session():
        yield db

    app.dependency_overrides[get_db] = session
    app.dependency_overrides[get_current_user] = lambda: env.actor
    env.actor.role = role
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        url = f"/application-profiles/{env.profile.id}/debt-schedule/rows/{env.first.id}/payoff"
        assert (await client.get(url)).status_code == 403
        assert (await client.patch(url, json=request.model_dump(mode="json"))).status_code == 403
