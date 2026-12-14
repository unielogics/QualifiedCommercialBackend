"""Exercise the application routes and real version store in an isolated database."""

from datetime import UTC, date, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

from app.db import get_db
from app.dealer_os.models import DealerDebt
from app.deps import get_current_user
from app.enums import Role
from app.models.application_profile import ApplicationProfile
from app.models.coverage_closing import CoverageClosing
from app.models.financing_plan import FinancingPlanRevision
from app.routers.financing_plan import router
from app.services import financing_plan
from app.tests._sqlite_schema import sqlite_session, sqlite_template


@pytest.fixture(scope="module")
def database(tmp_path_factory):
    return sqlite_template(tmp_path_factory, "financing_plan")


@pytest.fixture
async def file(database, tmp_path):
    async with sqlite_session(database, tmp_path) as db:
        user = SimpleNamespace(id=uuid4(), role=Role.LOAN_EXEC)
        profile = ApplicationProfile(id=uuid4(), financial_plan={"new_loan_amount": 65000})
        other = ApplicationProfile(id=uuid4())
        db.add_all([profile, other])
        await db.commit()
        app = FastAPI()
        app.include_router(router)
        app.dependency_overrides[get_db] = lambda: db
        app.dependency_overrides[get_current_user] = lambda: user
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            yield SimpleNamespace(
                db=db,
                profile=profile,
                user=user,
                other=other,
                path=f"/application-profiles/{profile.id}/financing-plan",
                api=client,
            )


@pytest.fixture
def mock_obligations(file, monkeypatch):
    file.debt = {
        "id": f"row:{uuid4()}",
        "lender": "A",
        "balance": 600,
        "payoff": 550,
        "monthly": 40,
    }
    cockpit = AsyncMock(return_value={"debt": {"obligations": [file.debt]}})
    monkeypatch.setattr(financing_plan.financial_cockpit, "load_cockpit", cockpit)


def loan(name="Loan", **changes):
    return {
        "id": str(uuid4()),
        "name": name,
        "funder": "",
        "included": True,
        "program_key": None,
        "amount_mode": "typed",
        "amount": 10000,
        "funds": 0,
        "fee_pct": 1,
        "fee_basis": "loan",
        "closing_costs": 0,
        "reserve_pct": 0,
        "term_months": 12,
        "io_months": 0,
        "rate_pct": 7,
        "extra_monthly": 0,
        "structure": "amortizing",
        "frequency": "monthly",
        "start_month": 1,
        "takeout_id": None,
        "stackable": False,
        "linked_ids": [],
        "debt_ids": [],
        "collateral": [],
        **changes,
    }


def plan(*loans, rev=0, **changes):
    return {
        "expected_revision": rev,
        "plan": {
            "loans": list(loans),
            "basis": "documented",
            "funding_date": None,
            "add_backs": [],
            "income_override": None,
            "override_note": "",
            **changes,
        },
    }


def decision(loan, version=1, **changes):
    return {
        "loan_id": loan["id"],
        "version": version,
        "decision": {
            "desk": "approved",
            "lender": "pending",
            "conditions": [],
            "client": "pending",
            "response_basis": "signed",
            "processing_offer": False,
            "closing": "pending",
            "closing_date": None,
            "consulting_fee": 0,
            "ach_authorized": False,
            "note": "",
            **changes,
        },
    }


async def save(file, *loans, rev=0, status=200, **changes):
    response = await file.api.put(file.path, json=plan(*loans, rev=rev, **changes))
    assert response.status_code == status, response.text
    return response.json()


async def track(file, rev, *updates, status=200):
    response = await file.api.post(
        file.path + "/decisions", json={"expected_revision": rev, "updates": list(updates)}
    )
    assert response.status_code == status, response.text
    return response.json()


async def test_file_scope_access_and_actual_serviced_loans(file):
    def actual(profile, status="closed", **extra):
        return CoverageClosing(
            id=uuid4(),
            profile_id=profile.id,
            term_kind="application_term_sheet",
            term_sheet_id=uuid4(),
            term_sheet_version=1,
            offer_item_id=uuid4(),
            decision_at=datetime(2026, 1, 1, tzinfo=UTC),
            terms={"amount": "1234.56"},
            payoffs=[],
            status=status,
            closing_date=date(2026, 1, 2),
            creditor_name="Actual",
            **extra,
        )

    current = actual(file.profile)
    prior = actual(file.profile, refinanced_by_id=current.id)
    file.db.add_all([current, prior, actual(file.profile, "accepted"), actual(file.other)])
    await file.db.commit()
    response = (await file.api.get(file.path)).json()
    assert response["plan"] is None and response["revision"] == 0
    assert {row["id"]: row["status"] for row in response["servicing"]} == {
        str(current.id): "needs_schedule",
        str(prior.id): "refinanced",
    }
    assert all(row["principal"] == 1234.56 for row in response["servicing"])
    assert (
        await file.api.get(file.path.replace(str(file.profile.id), str(uuid4())))
    ).status_code == 404
    file.user.role = Role.BROKER
    assert (await file.api.get(file.path)).status_code == 403
    await save(file, loan(), status=403)
    await track(file, 0, decision(loan()), status=403)


async def test_independent_versions_stale_writes_and_atomic_batches(file):
    a = loan("One")
    b = loan("Two", included=False)
    await save(file, a, b)
    await save(file, a, status=409)
    await track(file, 0, decision(a), status=409)
    await track(file, 1, decision(a), decision(b, version=2), status=409)
    await track(file, 1, decision(a), decision(a), status=422)
    assert (await file.api.get(file.path)).json()["decisions"] == {}
    await track(file, 1, decision(a), decision(b))
    reordered = await save(file, b, a, rev=2)
    assert reordered["versions"] == {a["id"]: 1, b["id"]: 1}
    assert set(reordered["decisions"]) == {a["id"], b["id"]}
    a["rate_pct"] = 6
    edited = await save(file, a, b, rev=3)
    assert edited["versions"] == {a["id"]: 2, b["id"]: 1}
    assert set(edited["decisions"]) == {b["id"]}
    await track(file, 4, decision(a), status=409)
    assert (await file.api.get(file.path)).json()["versions"] == edited["versions"]
    assert (await file.api.get(file.path.replace(str(file.profile.id), str(file.other.id)))).json()[
        "plan"
    ] is None
    await save(file, a, rev=4)
    assert (await save(file, a, b, rev=5))["versions"][b["id"]] == 2
    first = await file.db.get(FinancingPlanRevision, (file.profile.id, 1))
    assert first.snapshot["plan"]["loans"][0]["rate_pct"] == 7 and first.recorded_by == file.user.id
    assert file.profile.financial_plan == {"new_loan_amount": 65000}


async def test_scoped_history_suppresses_unchanged_revisions_and_keeps_version_changes(file):
    a, b = loan("One"), loan("Unrelated", included=False)
    await save(file, a, b)
    await track(file, 1, decision(b, note="Private lender note"))
    await track(file, 2, decision(a))
    await save(file, b, a, rev=3)
    await save(file, b, a, rev=4, funding_date="2027-01-01")
    await save(file, b, a, rev=5, funding_date="2027-02-01")
    await save(file, b, a, rev=6, funding_date="2027-02-01", basis="reviewed")
    path = file.path + f"/loans/{a['id']}/history"
    response = await file.api.get(path)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["profile_id"] == str(file.profile.id) and body["loan_id"] == a["id"]
    assert "Private lender note" not in response.text and "Unrelated" not in response.text
    assert [(item["revision"], item["version"]) for item in body["entries"]] == [
        (6, 3),
        (5, 2),
        (3, 1),
        (1, 1),
    ]
    assert all(item["loan"] == a and item["recorded_at"] for item in body["entries"])
    assert body["entries"][0]["decision"] is None
    assert body["entries"][2]["decision"]["desk"] == "approved"
    assert (
        await file.api.get(path.replace(str(file.profile.id), str(file.other.id)))
    ).status_code == 404
    file.user.role = Role.BROKER
    assert (await file.api.get(path)).status_code == 403


async def test_archived_funded_takeout_retains_terms_when_the_file_moves_forward(file):
    bridge = loan("Bridge")
    a = loan("Permanent", start_month=6, takeout_id=bridge["id"])
    await save(file, bridge, a)
    progress = {}
    for revision, patch in enumerate(
        (
            {"desk": "approved"},
            {"lender": "approved"},
            {"client": "sent"},
            {"client": "accepted"},
            {"closing": "scheduled", "closing_date": "2025-02-02"},
            {"closing": "funded", "note": "Verified"},
        ),
        start=1,
    ):
        progress.update(patch)
        await track(file, revision, decision(a, **progress))
    a["included"] = False
    result = await save(file, bridge, a, funding_date="2029-05-01", rev=7)
    assert result["versions"] == {bridge["id"]: 2, a["id"]: 1}
    assert result["decisions"][a["id"]]["closing_date"] == "2025-02-02"
    await save(file, {**bridge, "amount": 500}, a, rev=8, funding_date="2029-05-01", status=409)


async def test_real_cockpit_accepts_only_this_files_active_confirmed_debt(file):
    def debt(profile, origin="admin", status="active"):
        return DealerDebt(
            id=uuid4(),
            profile_id=profile.id,
            lender="Equipment note",
            monthly_payment=290,
            balance=550,
            origin=origin,
            status=status,
        )

    active = debt(file.profile)
    foreign = debt(file.other)
    inferred = debt(file.profile, origin="ai_draft")
    settled = debt(file.profile, status="paid_off")
    file.db.add_all([active, foreign, inferred, settled])
    await file.db.commit()
    for row in (foreign, inferred, settled):
        await save(file, loan(debt_ids=[f"row:{row.id}"]), status=409)
    key = f"row:{active.id}"
    a = loan(debt_ids=[key])
    saved = await save(file, a)
    assert saved["payoffs"][key]["payoff"] == 550
    assert saved["payoffs"][key]["monthly"] == 290
    active.monthly_payment = 310
    await file.db.commit()
    await track(file, 1, decision(a), status=409)
    revised = await save(file, a, rev=1)
    assert revised["versions"][a["id"]] == 2
    assert revised["payoffs"][key]["monthly"] == 310


@pytest.mark.usefixtures("mock_obligations")
async def test_exclusive_payoffs_links_and_optional_alternatives(file):
    a = loan("A", debt_ids=[file.debt["id"]], stackable=True)
    b = loan("B", stackable=True)
    await save(file, a, a, status=422)
    await save(file, a, b, status=422)
    a["linked_ids"] = [b["id"]]
    await save(file, a, b, status=422)
    b["linked_ids"] = [a["id"]]
    await save(file, a, {**b, "stackable": False}, status=422)
    await save(file, a, {**b, "debt_ids": a["debt_ids"]}, status=422)
    await save(file, a, {**b, "debt_ids": [str(uuid4())]}, status=409)
    await save(file, a, {**b, "debt_ids": a["debt_ids"] * 2}, status=422)
    c = loan("C", amount=0, included=False, debt_ids=a["debt_ids"])
    file.debt["today"] = {"estimate": 525}
    file.debt["in_debt_service"] = True
    snapshot = (await save(file, a, b, c))["payoffs"]
    assert snapshot == {
        file.debt["id"]: {
            "lender": "A",
            "balance": 600,
            "monthly": 40,
            "payoff": 550,
            "payoff_requires_review": False,
            "in_debt_service": True,
        }
    }
    await track(file, 1, decision(c), status=422)
    file.debt["today"] = {"estimate": 500}
    assert (await track(file, 1, decision(a), decision(b)))["payoffs"] == snapshot
    file.debt["payoff"] += 25
    assert (await file.api.get(file.path)).json()["payoffs"] == snapshot
    await track(file, 2, decision(a, lender="submitted"), status=409)
    result = await save(file, a, b, c, rev=2)
    assert result["payoffs"][file.debt["id"]]["payoff"] == 575
    assert result["versions"] == {a["id"]: 2, b["id"]: 1, c["id"]: 2}
    assert set(result["decisions"]) == {b["id"]}


async def test_later_takeout_links_are_directional_and_independent(file):
    a = loan("Bridge")
    b = loan("Permanent", start_month=5, takeout_id=a["id"])
    await save(file, a, {**b, "start_month": 1}, status=422)
    await save(file, a, {**b, "start_month": 13}, status=422)
    await save(file, {**a, "included": False}, b, status=422)
    await save(file, a, b, {**b, "id": str(uuid4())}, status=422)
    await save(file, b, a)
    await track(file, 1, decision(b), decision(a))
    b["term_months"] = 24
    change = await save(file, a, b, rev=2)
    assert change["versions"] == {a["id"]: 1, b["id"]: 2}
    assert set(change["decisions"]) == {a["id"]}
    a["extra_monthly"] = 9000
    change = await save(file, a, b, rev=3)
    assert change["versions"] == {a["id"]: 2, b["id"]: 3}
    assert change["decisions"] == {}
    await track(file, 4, decision(b, version=3), status=422)


@pytest.mark.usefixtures("mock_obligations")
async def test_tracker_is_sequential_and_does_not_post_actual_funding(file):
    a = loan(included=False, debt_ids=[file.debt["id"]])
    await save(file, a)
    await track(file, 1, decision(a, desk="exception"), status=422)
    await track(file, 1, decision(a, lender="approved"), status=422)
    await track(file, 1, decision(a))
    condition = {"label": "Updated statement", "cleared": False}
    await track(file, 2, decision(a, lender="conditional", conditions=[condition]))
    await track(file, 3, decision(a, lender="approved", conditions=[condition]), status=422)
    cleared = {"lender": "approved", "conditions": [{**condition, "cleared": True}]}
    await track(file, 3, decision(a, **cleared))
    await track(file, 4, decision(a, **cleared, client="sent"), status=422)
    a["included"] = True
    await save(file, a, rev=4)
    await track(file, 5, decision(a, **cleared, client="accepted"), status=422)
    await track(file, 5, decision(a, **cleared, client="sent"))
    await save(file, {**a, "included": False}, rev=6, status=409)
    await save(file, rev=6, status=409)
    accepted = {**cleared, "client": "accepted"}
    await track(file, 6, decision(a, **accepted))
    await track(file, 7, decision(a, **accepted, closing="scheduled"), status=422)
    await track(file, 7, decision(a, **accepted, closing="scheduled", closing_date="2025-01-01"))
    await track(
        file,
        8,
        decision(a, **accepted, closing="funded", closing_date="2099-01-01", note="Future"),
        status=422,
    )
    posted = decision(
        a, **accepted, closing="funded", closing_date="2025-01-01", note="External report"
    )
    result = await track(file, 8, posted)
    assert result["servicing"] == []
    assert await file.db.scalar(select(CoverageClosing.id)) is None
    assert (
        file.profile.accepted_terms_ref is None and file.profile.underwriting_funded_amount is None
    )
    await track(file, 9, posted, status=409)
    await save(file, rev=9, status=409)
    await save(file, {**a, "term_months": 30}, rev=9, status=409)
    file.debt["payoff"] = 950
    revised = await save(file, a, loan(included=False), rev=9)
    assert revised["payoffs"][file.debt["id"]]["payoff"] == 550
    assert revised["versions"][a["id"]] == 1
    archived = {**a, "included": False}
    new = loan("New")
    result = await save(file, archived, new, rev=10, funding_date="2028-02-01")
    assert result["decisions"][a["id"]] == posted["decision"]
    assert result["versions"][a["id"]] == 1
    result = await save(file, archived, new, rev=11, funding_date="2028-03-01")
    assert result["versions"] == {a["id"]: 1, new["id"]: 2}
    await save(file, {**archived, "amount": 99}, new, rev=12, status=409)
    await save(file, new, rev=12, status=409)
    history = (await file.api.get(file.path + f"/loans/{a['id']}/history")).json()
    assert history["entries"][0]["revision"] == 11
    assert history["entries"][0]["loan"] == archived
    assert history["entries"][0]["decision"] == posted["decision"]


@pytest.mark.usefixtures("mock_obligations")
async def test_limits_and_unverified_payoff_block_approval(file):
    for invalid in (
        {"term_months": 481},
        {"start_month": 121},
        {"fee_pct": 100},
        {"io_months": 13},
        {"amount": -1},
        {"versions": {}},
        {"amount": False},
    ):
        await save(file, loan(**invalid), status=422)
    await save(file, *(loan(included=False) for _ in range(25)), status=422)
    await save(
        file,
        loan(amount_mode="built", funds=500, fee_pct=99),
        income_override=1e11,
        override_note="excess",
        status=422,
    )
    a = loan(debt_ids=[file.debt["id"]], amount=500)
    await save(file, a)
    await track(file, 1, decision(a), status=422)
    file.debt["payoff_requires_review"] = True
    await save(file, {**a, "amount": 5000}, rev=1)
    await track(file, 2, decision(a, version=2), status=422)


async def test_income_basis_needs_explanation_and_preserves_loan_versions(file):
    a = loan()
    await save(file, a)
    await save(file, a, rev=1, income_override=-500, override_note=" ", status=422)
    revised = await save(file, a, rev=1, income_override=-500, override_note="Adjusted EBITDA")
    assert revised["plan"]["income_override"] == -500
    assert revised["versions"][a["id"]] == 1


@pytest.mark.usefixtures("mock_obligations")
async def test_takeout_with_reserve_and_month_end_principal(file):
    bridge = loan(
        "Bridge",
        debt_ids=[file.debt["id"]],
        frequency="weekly",
        amount_mode="built",
        funds=1000,
        structure="interest_only",
        fee_pct=0,
        reserve_pct=10,
        extra_monthly=100,
    )
    # Gross = 550 + 1,000 + 55. After two extra payments less the reserve, 1,350 is due.
    takeout = loan("Takeout", takeout_id=bridge["id"], amount=1349, fee_pct=0, start_month=3)
    await save(file, bridge, takeout)
    await track(file, 1, decision(takeout), status=422)
    await save(file, bridge, {**takeout, "amount": 1350}, rev=1)
    await track(file, 2, decision(takeout, version=2))
