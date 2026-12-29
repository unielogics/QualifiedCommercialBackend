"""The servicing access card resolves persisted identities without granting access."""

# Reuse the isolated SQLite fixtures; provider methods are mocked there.
# ruff: noqa: F811
from datetime import UTC, datetime
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy import select

from app.enums import Role
from app.models.client import Client
from app.models.user_access import UserAccessEvent, UserLoanAccess
from app.routers import client_access as access
from app.tests.test_client_access_management import desk, edit, template_database  # noqa: F401
from app.tests.test_file_clients import _file
from app.tests.test_loan_portal_access import facility


@pytest.fixture(autouse=True)
def enabled(monkeypatch):
    monkeypatch.setattr(access, "get_settings", lambda: SimpleNamespace(
        loan_portal_enabled=True, frontend_app_url="https://funding.example.test",
        audit_app_url="https://audit.example.test",
    ))


async def lookup(desk, loan):
    return await desk.api.get(f"/admin/client-access/loans/{loan.id}")


async def test_lookup_is_read_only_exact_and_settings_mutations_stay_synced(desk):
    loan, _ = await facility(desk.db, desk.client)
    sibling, _ = await facility(desk.db, desk.client)
    unrelated = Client(name=desk.client.name, email=desk.borrower.email)
    desk.db.add(unrelated)
    await desk.db.commit()
    initial = await lookup(desk, loan)
    assert initial.status_code == 200, initial.text
    (customer,) = initial.json()["customers"]
    assert customer["subject"]["user_id"] == str(desk.borrower.id)
    assert not customer["product_enabled"] and not customer["facility_enabled"]
    assert not customer["can_open_loan"]
    assert not (await desk.db.scalars(select(UserAccessEvent))).all()
    access.clerk_service.invite_user.assert_not_awaited()
    result = await edit(desk, desk.borrower, ["funding", "loans"], loan_facility_ids=[str(loan.id), str(sibling.id)])
    assert result.status_code == 200, result.text
    (customer,) = (await lookup(desk, loan)).json()["customers"]
    assert customer["product_enabled"] and customer["facility_enabled"] and customer["can_open_loan"]
    assert (await edit(desk, desk.borrower, ["funding", "loans"], loan_facility_ids=[str(sibling.id)])).status_code == 200
    assert not (await lookup(desk, loan)).json()["customers"][0]["facility_enabled"]
    assert (await lookup(desk, sibling)).json()["customers"][0]["can_open_loan"]
    history = (await desk.api.get(f"/admin/client-access/subjects/client/{desk.client.id}")).json()["access_history"]
    assert history[0]["after_state"]["loan_facility_ids"] == [str(sibling.id)]
    access.clerk_service.invite_user.assert_not_awaited()


async def test_last_facility_can_be_revoked_without_removing_other_rights(desk):
    loan, _ = await facility(desk.db, desk.client)
    await desk.db.commit()
    # An initial capability with no facility is still invalid.
    assert (await edit(desk, desk.borrower, ["funding", "loans"], loan_facility_ids=[])).status_code == 422
    assert (await edit(desk, desk.borrower, ["funding", "loans"], loan_facility_ids=[str(loan.id)])).status_code == 200
    revoked = await edit(desk, desk.borrower, ["funding", "loans"], loan_facility_ids=[])
    assert revoked.status_code == 200, revoked.text
    assert set(revoked.json()["account_types"]) == {"funding", "loans"}
    assert revoked.json()["account_status"] == "active"
    assert revoked.json()["loan_facility_ids"] == []
    (customer,) = (await lookup(desk, loan)).json()["customers"]
    assert customer["product_enabled"] and not customer["facility_enabled"] and not customer["can_open_loan"]
    async with desk.sessions() as db:
        grant = await db.scalar(select(UserLoanAccess).where(UserLoanAccess.facility_id == loan.id))
        assert not grant.enabled and grant.revoked_by_user_id == desk.admin.id and grant.revoked_at


@pytest.mark.parametrize("source", ["intake", "loan", "dealer"])
async def test_legacy_source_ownership_is_resolved_without_email_matching(desk, source):
    if source == "intake":
        intake, _, _ = await _file(desk.db, client=desk.client, with_profile=False)
        fields = {"intake_id": intake.id}
        expected = desk.borrower
    elif source == "loan":
        from app.models.loan import Loan
        original = Loan(client_id=desk.client.id, deal_id=str(uuid4())[:12], address="Synthetic address", type="dscr", amount=10000)
        desk.db.add(original)
        await desk.db.flush()
        fields = {"loan_id": original.id}
        expected = desk.borrower
    else:
        fields = {"dealer_id": desk.legacy.id}
        expected = desk.dealer
    loan, _ = await facility(desk.db, **fields)
    await desk.db.commit()
    response = await lookup(desk, loan)
    assert response.status_code == 200, response.text
    (customer,) = response.json()["customers"]
    assert customer["subject"]["user_id"] == str(expected.id)


async def test_unclaimed_bookkeeping_client_never_supplants_explicit_dealer_login(desk):
    client = Client(name="Unclaimed bookkeeping", email=desk.dealer.email)
    desk.db.add(client)
    await desk.db.flush()
    loan, _ = await facility(desk.db, client, dealer_id=desk.legacy.id)
    await desk.db.commit()
    (customer,) = (await lookup(desk, loan)).json()["customers"]
    assert customer["subject"]["user_id"] == str(desk.dealer.id)
    # Claiming the Client by another login changes authoritative ownership.
    desk.client.user_id = None
    await desk.db.flush()
    client.user_id = desk.borrower.id
    await desk.db.commit()
    (customer,) = (await lookup(desk, loan)).json()["customers"]
    assert customer["subject"]["user_id"] == str(desk.borrower.id)


async def test_unclaimed_intake_uses_existing_invitation_subject(desk):
    intake, _, profile = await _file(desk.db, email="new-customer@example.test")
    loan, _ = await facility(desk.db)
    loan.profile_id = profile.id
    await desk.db.commit()
    (customer,) = (await lookup(desk, loan)).json()["customers"]
    assert customer["subject"]["subject_kind"] == "intake"
    assert customer["subject"]["subject_id"] == str(intake.id)
    assert not customer["subject"]["user_id"]
    access.clerk_service.invite_user.assert_not_awaited()


@pytest.mark.parametrize("blocked", ["deleted", "staff", "suspended", "service"])
async def test_ineligible_accounts_and_service_state_fail_closed(desk, monkeypatch, blocked):
    loan, _ = await facility(desk.db, desk.client)
    await desk.db.commit()
    assert (await edit(desk, desk.borrower, ["funding", "loans"], loan_facility_ids=[str(loan.id)])).status_code == 200
    if blocked == "deleted":
        desk.borrower.deleted_at = datetime.now(UTC)
    elif blocked == "staff":
        desk.borrower.role = Role.LOAN_EXEC
    elif blocked == "suspended":
        desk.borrower.account_status = "suspended"
    else:
        monkeypatch.setattr(access, "get_settings", lambda: SimpleNamespace(loan_portal_enabled=False))
    await desk.db.commit()
    result = (await lookup(desk, loan)).json()
    if blocked in {"deleted", "staff"}:
        assert not result["customers"] and result["guidance"]
    else:
        assert result["customers"] and not result["customers"][0]["can_open_loan"]


async def test_no_source_closed_state_and_super_admin_boundary(desk):
    loan, _ = await facility(desk.db)
    # A stale facility grant and identical contact information are not lineage.
    desk.db.add(UserLoanAccess(user_id=desk.borrower.id, facility_id=loan.id, enabled=True))
    await desk.db.commit()
    assert not (await lookup(desk, loan)).json()["customers"]
    loan.status = "accepted"
    await desk.db.commit()
    result = (await lookup(desk, loan)).json()
    assert not result["customers"] and "closed" in result["guidance"]
    assert (await desk.api.get(f"/admin/client-access/loans/{uuid4()}")).status_code == 404
    desk.actor = desk.borrower.id
    assert (await lookup(desk, loan)).status_code == 403


@pytest.mark.parametrize("unavailable", ["archived", "training"])
async def test_unavailable_dealer_source_does_not_offer_a_customer(desk, unavailable):
    loan, _ = await facility(desk.db, dealer_id=desk.legacy.id)
    if unavailable == "archived":
        desk.legacy.archived_at = datetime.now(UTC)
    else:
        desk.legacy.is_training = True
    await desk.db.commit()
    result = (await lookup(desk, loan)).json()
    assert not result["customers"] and result["guidance"]
