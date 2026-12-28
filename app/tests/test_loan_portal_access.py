"""Isolated ORM checks for customer capability and exact facility scope."""

# Imported pytest fixtures are deliberately named as test parameters.
# ruff: noqa: F811

from datetime import UTC, date, datetime
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi import HTTPException
from sqlalchemy import select

from app.dealer_os.models import DealerBusiness
from app.deps import _enforce_external_product_boundary
from app.models.application_profile import ApplicationProfile
from app.models.client import Client
from app.models.coverage_closing import CoverageClosing
from app.models.loan import Loan
from app.models.user import User
from app.models.user_access import UserLoanAccess, UserProductAccess
from app.services import loan_portal_access as portal
from app.services.user_access import ensure_legacy_product_access
from app.tests.test_client_access_management import desk, edit, template_database  # noqa: F401
from app.tests.test_file_clients import _file
from app.tests.test_user_access import _external_user, _request


async def facility(db, client=None, **profile_fields):
    profile = ApplicationProfile(
        id=uuid4(), client_id=client.id if client else None, **profile_fields
    )
    row = CoverageClosing(
        id=uuid4(),
        profile_id=profile.id,
        term_kind="application_term_sheet",
        term_sheet_id=uuid4(),
        term_sheet_version=1,
        offer_item_id=uuid4(),
        decision_at=datetime.now(UTC),
        terms={"amount": "10000"},
        payoffs=[],
        status="closed",
        revision=1,
        closing_date=date(2026, 1, 1),
    )
    db.add_all([profile, row])
    await db.flush()
    return row, profile


@pytest.fixture(autouse=True)
def portal_enabled(monkeypatch):
    monkeypatch.setattr(portal, "get_settings", lambda: SimpleNamespace(loan_portal_enabled=True))


async def test_staff_grant_exact_scope_preserves_other_capabilities_and_revocation(desk):
    own, _ = await facility(desk.db, desk.client)
    other, _ = await facility(desk.db)
    await desk.db.commit()
    invalid = await edit(
        desk, desk.borrower, ["funding", "loans"], loan_facility_ids=[str(other.id)]
    )
    assert invalid.status_code == 404
    empty = await edit(desk, desk.borrower, ["funding", "loans"], loan_facility_ids=[])
    assert empty.status_code == 422
    enabled = await edit(desk, desk.borrower, ["funding", "loans"], loan_facility_ids=[str(own.id)])
    assert enabled.status_code == 200, enabled.text
    assert set(enabled.json()["account_types"]) == {"funding", "loans"}
    # Omitting scope means keep the explicit assignment, including after disable.
    for products in (["funding", "loans"], ["funding"], ["funding", "loans"]):
        updated = await edit(desk, desk.borrower, products)
        assert updated.status_code == 200, updated.text
        assert updated.json()["loan_facility_ids"] == [str(own.id)]
    details = await desk.api.get(f"/admin/client-access/subjects/client/{desk.client.id}")
    assert {loan["id"] for loan in details.json()["available_loan_facilities"]} == {str(own.id)}
    assert details.json()["loan_facility_ids"] == [str(own.id)]


async def test_loans_only_does_not_gain_funding_at_signin(desk):
    own, _ = await facility(desk.db, desk.client)
    await desk.db.commit()
    result = await edit(desk, desk.borrower, ["loans"], loan_facility_ids=[str(own.id)])
    assert result.status_code == 200, result.text
    async with desk.sessions() as db:
        user = await db.get(type(desk.borrower), desk.borrower.id)
        # Remove disabled compatibility rows to exercise independently provisioned logins.
        rows = (
            await db.scalars(select(UserProductAccess).where(UserProductAccess.user_id == user.id))
        ).all()
        for row in rows:
            if row.product != "loans":
                await db.delete(row)
        await db.flush()
        assert not await ensure_legacy_product_access(db, user)
        assert set(
            (
                await db.scalars(
                    select(UserProductAccess.product).where(UserProductAccess.user_id == user.id)
                )
            ).all()
        ) == {"loans"}


async def test_grant_and_live_lineage_required_for_every_read(desk):
    shared_bucket = uuid4()
    own, profile = await facility(desk.db, desk.client, primary_bucket_id=shared_bucket)
    sibling, _ = await facility(desk.db, desk.client, primary_bucket_id=shared_bucket)
    foreign, _ = await facility(desk.db, primary_bucket_id=shared_bucket)
    await desk.db.commit()
    assert (
        await edit(desk, desk.borrower, ["loans"], loan_facility_ids=[str(own.id)])
    ).status_code == 200
    async with desk.sessions() as db:
        user = await db.get(type(desk.borrower), desk.borrower.id)
        assert [row.id for row in await portal.accessible_loans(db, user)] == [own.id]
        assert (await portal.require_loan_access(db, user, own.id)).id == own.id
        # Even a stale/manual facility row cannot override current ownership.
        db.add(UserLoanAccess(user_id=user.id, facility_id=foreign.id, enabled=True))
        await db.flush()
        for forbidden in (sibling.id, foreign.id, uuid4()):
            with pytest.raises(HTTPException) as denied:
                await portal.require_loan_access(db, user, forbidden)
            assert denied.value.status_code == 404
        live_profile = await db.get(ApplicationProfile, profile.id)
        live_profile.client_id = uuid4()
        await db.flush()
        assert await portal.accessible_loans(db, user) == []


@pytest.mark.parametrize("disabled", ["flag", "account", "product", "facility", "deleted"])
async def test_each_access_switch_revokes_existing_session(desk, monkeypatch, disabled):
    own, _ = await facility(desk.db, desk.client)
    await desk.db.commit()
    assert (
        await edit(desk, desk.borrower, ["loans"], loan_facility_ids=[str(own.id)])
    ).status_code == 200
    async with desk.sessions() as db:
        user = await db.get(type(desk.borrower), desk.borrower.id)
        if disabled == "flag":
            monkeypatch.setattr(
                portal, "get_settings", lambda: SimpleNamespace(loan_portal_enabled=False)
            )
        elif disabled == "account":
            user.account_status = "suspended"
        elif disabled == "deleted":
            user.deleted_at = datetime.now(UTC)
        elif disabled == "product":
            grant = await db.scalar(
                select(UserProductAccess).where(
                    UserProductAccess.user_id == user.id, UserProductAccess.product == "loans"
                )
            )
            grant.enabled = False
        else:
            grant = await db.scalar(select(UserLoanAccess).where(UserLoanAccess.user_id == user.id))
            grant.enabled = False
        await db.flush()
        with pytest.raises(HTTPException) as denied:
            await portal.require_loan_access(db, user, own.id)
        assert denied.value.status_code in {403, 404}


def test_loans_only_default_denies_funding_and_general_messages(monkeypatch):
    monkeypatch.setattr("app.deps.get_settings", lambda: SimpleNamespace(loan_portal_enabled=True))
    user = _external_user(products=("loans",))
    _enforce_external_product_boundary(user, _request("/api/v1/loan-portal/loans"))
    _enforce_external_product_boundary(user, _request("/api/v1/auth/me"))
    for path in (
        "/api/v1/loans",
        "/api/v1/clients",
        "/api/v1/application-profiles",
        "/api/v1/communications",
        "/api/v1/ai/threads",
        "/api/v1/dealer-os/dealers",
    ):
        with pytest.raises(HTTPException) as denied:
            _enforce_external_product_boundary(user, _request(path))
        assert denied.value.status_code == 403


def test_funding_or_audit_does_not_implicitly_grant_portal(monkeypatch):
    monkeypatch.setattr("app.deps.get_settings", lambda: SimpleNamespace(loan_portal_enabled=True))
    for products in (("funding",), ("audit",), ("funding", "audit")):
        with pytest.raises(HTTPException):
            _enforce_external_product_boundary(
                _external_user(products=products), _request("/api/v1/loan-portal")
            )


@pytest.mark.parametrize("source", ["intake", "loan", "dealer"])
async def test_explicit_legacy_source_lineages_work_without_funding_access(desk, source):
    if source == "intake":
        intake, _, _ = await _file(desk.db, client=desk.client, with_profile=False)
        fields = {"intake_id": intake.id}
    elif source == "loan":
        loan = Loan(
            client_id=desk.client.id,
            deal_id=str(uuid4())[:12],
            address="Synthetic test property",
            type="dscr",
            amount=10000,
        )
        desk.db.add(loan)
        await desk.db.flush()
        fields = {"loan_id": loan.id}
    else:
        dealer = DealerBusiness(name="Synthetic test business", dealer_user_id=desk.borrower.id)
        desk.db.add(dealer)
        await desk.db.flush()
        fields = {"dealer_id": dealer.id}
    own, _ = await facility(desk.db, **fields)
    await desk.db.commit()
    result = await edit(desk, desk.borrower, ["loans"], loan_facility_ids=[str(own.id)])
    assert result.status_code == 200, result.text
    assert result.json()["account_types"] == ["loans"]
    async with desk.sessions() as db:
        user = await db.get(User, desk.borrower.id)
        assert (await portal.require_loan_access(db, user, own.id)).id == own.id


async def test_existing_invitation_flow_can_create_servicing_only_login(desk):
    intake, _, _ = await _file(desk.db, email="new-loan-owner@example.test", with_profile=False)
    own, _ = await facility(desk.db, intake_id=intake.id)
    await desk.db.commit()
    invited = await desk.api.post(
        "/admin/client-access/invite",
        json={
            "subject_kind": "intake",
            "subject_id": str(intake.id),
            "email": intake.email,
            "account_types": ["loans"],
            "loan_facility_ids": [str(own.id)],
            "reason": "Invite the verified owner to their closed facility",
        },
    )
    assert invited.status_code == 201, invited.text
    assert invited.json()["account_types"] == ["loans"]
    async with desk.sessions() as db:
        user = await db.scalar(select(User).where(User.email == intake.email))
        assert not await ensure_legacy_product_access(db, user)
        assert [row.id for row in await portal.accessible_loans(db, user)] == [own.id]


async def test_matching_email_never_authorizes_unlinked_intake_facility(desk):
    intake, _, _ = await _file(desk.db, email=desk.borrower.email, with_profile=False)
    foreign, _ = await facility(desk.db, intake_id=intake.id)
    await desk.db.commit()
    result = await edit(desk, desk.borrower, ["loans"], loan_facility_ids=[str(foreign.id)])
    assert result.status_code == 404


async def test_dealer_owner_can_service_unclaimed_file_client_but_not_another_login(desk):
    bookkeeping_client = Client(name="Dealer file client")
    desk.db.add(bookkeeping_client)
    await desk.db.flush()
    own, profile = await facility(desk.db, bookkeeping_client, dealer_id=desk.legacy.id)
    await desk.db.commit()
    result = await edit(desk, desk.dealer, ["audit", "loans"], loan_facility_ids=[str(own.id)])
    assert result.status_code == 200, result.text
    async with desk.sessions() as db:
        user = await db.get(User, desk.dealer.id)
        assert (await portal.require_loan_access(db, user, own.id)).id == own.id
        # Assigning this file-client to someone else invalidates the old grant.
        client = await db.get(Client, bookkeeping_client.id)
        client.user_id = uuid4()
        await db.flush()
        assert await portal.accessible_loans(db, user) == []
        assert (await db.get(ApplicationProfile, profile.id)).client_id == bookkeeping_client.id
