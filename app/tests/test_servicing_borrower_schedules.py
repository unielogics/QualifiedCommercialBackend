from datetime import date
from hashlib import sha256
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
from fastapi import HTTPException
from sqlalchemy import select
from starlette.requests import Request

from app.enums import Role
from app.models.payments import (
    AchMandate,
    PaymentFundingSource,
    PaymentTransfer,
    PrivateFundingPaymentPlan,
)
from app.routers import public_payments as room
from app.services import ach_authorization, filed_loan_ach, servicing_documents
from app.tests._sqlite_schema import sqlite_session, sqlite_template
from app.tests.test_filed_loan_ach import affirmation, file_and_loan
from app.tests.test_loan_servicing_payments import LocalLedger


@pytest.fixture(scope="module")
def template(tmp_path_factory):
    return sqlite_template(tmp_path_factory, "borrower_loan_schedules")


@pytest.mark.asyncio
async def test_signed_filed_plan_keeps_exact_consent_and_never_initiates_a_debit(
    template, tmp_path, monkeypatch
):
    async with sqlite_session(template, tmp_path) as db:
        profile, _, loan, contract, authority, _ = await file_and_loan(db)
        preview = await filed_loan_ach.preview(db, loan, profile)
        plan = await filed_loan_ach.prepare(
            db,
            loan,
            profile,
            affirmation(preview, contract, authority),
            NS(id=uuid4(), role=Role.LOAN_EXEC),
        )
        source = PaymentFundingSource(
            id=uuid4(),
            application_profile_id=profile.id,
            status="verified",
            owner_type="business",
            ach_class="CCD",
            account_mask="2468",
            account_subtype="checking",
            metadata_json={
                "business_account_attestation": {
                    "attested": True,
                    "attested_at": "recorded",
                    "room_link_id": str(uuid4()),
                }
            },
        )
        db.add(source)
        await db.flush()
        monkeypatch.setattr(room, "_private_enabled", lambda: None)
        link = NS(id=uuid4())
        monkeypatch.setattr(room, "_room", AsyncMock(return_value=(link, profile)))
        monkeypatch.setattr(room, "_state", AsyncMock(return_value={"ok": True}))
        monkeypatch.setattr(
            room.pay,
            "_profile_identity",
            AsyncMock(return_value=("CRM label", "Owner", "owner@example.com")),
        )
        certificate = Mock(return_value=b"test-certificate")
        monkeypatch.setattr(
            ach_authorization, "render_private_schedule_certificate_pdf", certificate
        )
        for method in (
            "store_mandate_proof",
            "ensure_mandate_proof_queued",
            "deliver_mandate_proof",
        ):
            monkeypatch.setattr(room.ach_fee_workflow, method, AsyncMock())

        request = Request({
            "type": "http",
            "headers": [(b"x-forwarded-for", b"198.51.100.7, 203.0.113.9")],
            "client": ("192.0.2.1", 1),
        })
        terms = ach_authorization.private_schedule_authorization_text(
            total_amount_cents=plan.total_amount_cents,
            business_name=plan.schedule_snapshot["borrower_name"],
            account_mask=source.account_mask,
            account_subtype=source.account_subtype,
        )
        terms_hash = sha256(terms.encode()).hexdigest()
        payload = room.RoomPrivatePlanAuthorize(
            passcode="123456",
            private_plan_id=plan.id,
            funding_source_id=source.id,
            typed_name="Sample Payer",
            consent=True,
            schedule_sha256=plan.schedule_sha256,
            authorization_text_sha256=terms_hash,
        )
        source.account_subtype = None
        with pytest.raises(HTTPException, match="Reconnect the business bank account"):
            await room.public_private_plan_authorize("test", plan.id, payload, request, db)
        source.account_subtype = "checking"
        with pytest.raises(HTTPException, match="Review the current ACH authorization"):
            await room.public_private_plan_authorize(
                "test", plan.id, payload.model_copy(update={"authorization_text_sha256": "a" * 64}), request, db,
            )
        assert await room.public_private_plan_authorize("test", plan.id, payload, request, db) == {
            "ok": True
        }
        assert await room.public_private_plan_authorize("test", plan.id, payload, request, db) == {
            "ok": True
        }
        mandate = (await db.scalars(select(AchMandate))).one()
        assert mandate.signer_session_id == str(link.id)
        assert source.holder_name == plan.schedule_snapshot["borrower_name"]
        assert source.holder_name in terms
        assert source.holder_name != mandate.payer_name
        assert mandate.ip_address == "203.0.113.9"
        assert "business checking (demand deposit) account ending 2468" in terms
        assert "Nacha Operating Rules" in terms
        assert "authorized to act for the payer business" in terms
        assert (

            mandate.private_plan_id == plan.id and mandate.obligation_sha256 == plan.schedule_sha256
        )
        assert (
            mandate.authorization_type == "fixed_business_ccd"
            and mandate.authorization_text_snapshot == terms
        )
        assert mandate.authorization_text_sha256 == sha256(terms.encode()).hexdigest()
        assert mandate.agreement_sha256 == contract.sha256
        certificate.assert_called_once()
        assert certificate.call_args.kwargs["filed_agreement"]["sha256"] == contract.sha256
        assert (
            certificate.call_args.kwargs["business_name"] == plan.schedule_snapshot["borrower_name"]
        )
        assert plan.status == "draft" and not (await db.scalars(select(PaymentTransfer))).all()
        # The client can revoke even before staff activation.
        await room.public_revoke_private_plan("test", plan.id, payload, request, db)
        assert mandate.status == "revoked" and plan.status == "paused"
        assert mandate.terminated_at == mandate.revoked_at
        assert mandate.retention_until > mandate.terminated_at


@pytest.mark.asyncio
async def test_current_schedule_selection_respects_loan_version_and_business():
    profile, other, first, second = (uuid4() for _ in range(4))
    db = LocalLedger()

    def plan(owner, facility, version):
        return PrivateFundingPaymentPlan(
            id=uuid4(),
            application_profile_id=owner,
            servicing_facility_id=facility,
            version=version,
            status="draft",
            creditor_name="Sample",
            first_due_date=date(2030, 1, 2),
            total_amount_cents=9000,
        )

    old, active, independent = (
        plan(profile, first, 1),
        plan(profile, first, 2),
        plan(profile, second, 3),
    )
    legacy, foreign = plan(profile, None, 4), plan(other, None, 5)
    try:
        db.session.add_all([old, active, independent, legacy, foreign])
        await db.flush()
        options = await room._private_plan_options(db, profile)
        assert [item["id"] for item in options] == [legacy.id, independent.id, active.id]
        assert (await room._current_private_plan(db, profile)).id == legacy.id
        assert (
            await room._current_private_plan(db, profile, plan_id=active.id, for_update=True)
        ).id == active.id
        assert await room._current_private_plan(db, profile, plan_id=old.id) is None
        assert await room._current_private_plan(db, profile, plan_id=foreign.id) is None
    finally:
        db.session.close()
        db.engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("posted_digest", [None, "0" * 64])
@pytest.mark.parametrize("filed", [True, False])
async def test_agreement_requires_the_displayed_schedule_digest(monkeypatch, posted_digest, filed):
    profile, plan = (
        NS(id=uuid4()),
        NS(id=uuid4(), filed_contract_id=uuid4() if filed else None, schedule_sha256="a" * 64),
    )
    monkeypatch.setattr(room, "_private_enabled", lambda: None)
    monkeypatch.setattr(room, "_room", AsyncMock(return_value=(None, profile)))
    monkeypatch.setattr(room.pay, "_lock_profile", AsyncMock())
    select_plan = AsyncMock(return_value=plan)
    monkeypatch.setattr(room, "_current_private_plan", select_plan)
    issue = AsyncMock()
    monkeypatch.setattr(room.pay, "create_ach_mandate", issue)
    data = room.RoomPrivatePlanAuthorize(
        passcode="123456",
        funding_source_id=uuid4(),
        typed_name="Example Owner",
        consent=True,
        schedule_sha256=posted_digest,
    )
    db = object()
    with pytest.raises(HTTPException, match="fixed installment schedule") as failure:
        await room.public_private_plan_authorize("test", plan.id, data, object(), db)
    assert failure.value.status_code == 409
    select_plan.assert_awaited_once_with(db, profile.id, plan_id=plan.id, for_update=True)
    issue.assert_not_awaited()


@pytest.mark.asyncio
async def test_borrower_download_is_pinned_to_the_reviewed_contract(monkeypatch):
    document = b"sample test bytes"
    plan = NS(
        id=uuid4(),
        filed_contract_id=uuid4(),
        servicing_facility_id=uuid4(),
        agreement_sha256=sha256(document).hexdigest(),
    )
    profile = NS(id=uuid4())
    monkeypatch.setattr(room, "_room", AsyncMock(return_value=(None, profile)))
    choice = AsyncMock(return_value=plan)
    monkeypatch.setattr(room, "_current_private_plan", choice)
    monkeypatch.setattr(room.pay, "_private_agreement_is_current", AsyncMock(return_value=True))
    download = AsyncMock(return_value=document)
    monkeypatch.setattr(servicing_documents, "filed_contract_pdf", download)
    db, access = object(), room.RoomPaymentAccess(passcode="123456")
    result = await room.public_private_plan_agreement("test", plan.id, access, object(), db)
    assert result.body == document and result.headers["cache-control"] == "no-store"
    choice.assert_awaited_once_with(db, profile.id, plan_id=plan.id)
    download.assert_awaited_once_with(db, plan.servicing_facility_id, plan.filed_contract_id)
    download.return_value = b"replacement"
    with pytest.raises(HTTPException, match="differs"):
        await room.public_private_plan_agreement("test", plan.id, access, object(), db)
    choice.return_value = None
    with pytest.raises(HTTPException) as missing:
        await room.public_private_plan_agreement("test", uuid4(), access, object(), db)
    assert missing.value.status_code == 404
