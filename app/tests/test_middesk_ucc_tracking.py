"""Reconcile fictional receipts and real file-level debt rows, never a provider call."""

import importlib.util
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations
from fastapi import FastAPI
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import Settings
from app.db import get_db
from app.dealer_os.models import DealerDebt
from app.deps import get_current_user
from app.enums import Role
from app.models.application_profile import ApplicationProfile
from app.models.financial_form_version import FinancialFormFamily, FinancialFormVersion
from app.models.financing_plan import FinancingPlanRevision
from app.models.funding_program import FundingProgramCatalog
from app.models.middesk_ucc_tracking import MiddeskUccRevision
from app.models.middesk_verify import MiddeskVerifyRun
from app.models.public_underwriting_intake import PublicUnderwritingIntake
from app.routers.middesk_verify import router
from app.services import middesk_verify
from app.tests._sqlite_schema import sqlite_session, sqlite_template
from app.tests.test_financing_plan import decision, loan, plan


@pytest.fixture(scope="module")
def template_database(tmp_path_factory):
    return sqlite_template(tmp_path_factory, "ucc_tracking")


def receipt(*filings):
    return {"ucc": {"status": "complete", "filings": list(filings), "filing_count": len(filings)}}


@pytest.fixture
async def file(template_database, tmp_path, monkeypatch):
    user = SimpleNamespace(id=uuid4(), role=Role.LOAN_EXEC)
    linked = PublicUnderwritingIntake(
        id=uuid4(),
        bucket_id=uuid4(),
        token_hash=str(uuid4()),
        full_name="Test Contact",
        email="private@example.test",
        business_name="Fixture Widgets LLC",
    )
    profile = ApplicationProfile(id=uuid4(), intake_id=linked.id)
    other = ApplicationProfile(id=uuid4())
    settings = Settings(
        _env_file=None,
        middesk_verify_enabled=True,
        middesk_verify_profile_ids=str(profile.id),
        middesk_production_key="mk_live_noncredential_fixture",
        middesk_sandbox_profile_ids="",
    )
    monkeypatch.setattr(middesk_verify, "get_settings", lambda: settings)
    monkeypatch.setattr(
        middesk_verify, "MiddeskVerifyClient", lambda: pytest.fail("Unexpected provider request")
    )
    first = dict(
        state="FL",
        filing_number="001-X",
        filing_date="2025-01-02",
        status="open",
        secured_parties=["Agent, as representative"],
        collateral="Accounts receivable",
    )
    second = dict(
        state="FL",
        filing_number="002-X",
        status="open",
        secured_parties=["Fixture Funding"],
        collateral_type="merchant_cash_advance",
    )
    run = MiddeskVerifyRun(
        id=uuid4(),
        profile_id=profile.id,
        provider_business_id=uuid4(),
        requested_by_user_id=user.id,
        request_id=uuid4(),
        reviewed_digest="d" * 64,
        status="needs_review",
        findings=[],
        research=receipt(first, second),
    )

    def debt(profile, lender, **kw):
        return DealerDebt(
            id=uuid4(), profile_id=profile.id, lender=lender, origin="admin", status="active", **kw
        )

    mca = debt(
        profile,
        "Explicit debt",
        category="mca",
        balance=530.25,
        monthly_payment=50,
        payoff_amount=520,
    )
    note = debt(profile, "Weekly loan", category="loan", payment_frequency="weekly")
    foreign = debt(other, "Another file", category="mca")
    inferred = debt(profile, "Unconfirmed")
    inferred.origin = "ai_draft"
    async with sqlite_session(template_database, tmp_path) as db:
        db.add_all([profile, linked, other, run, mca, note, foreign, inferred])
        await db.commit()

        async def database():
            async with AsyncSession(db.bind, expire_on_commit=False) as session:
                yield session
                await session.commit()

        app = FastAPI()
        app.include_router(router)
        app.dependency_overrides[get_current_user] = lambda: user
        app.dependency_overrides[get_db] = database
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://qc.test"
        ) as api:
            yield SimpleNamespace(
                db=db,
                user=user,
                settings=settings,
                profile=profile,
                other=other,
                linked=linked,
                api=api,
                path=f"/application-profiles/{profile.id}/middesk/production/ucc-tracking",
                run=run,
                first=first,
                second=second,
                mca=mca,
                note=note,
                mca_id=f"row:{mca.id}",
                note_id=f"row:{note.id}",
                foreign_id=f"row:{foreign.id}",
                draft_id=f"row:{inferred.id}",
            )


async def read(file):
    response = await file.api.get(file.path)
    assert response.status_code == 200, response.text
    assert response.headers["cache-control"] == "private, no-store"
    return response.json()


async def save(file, key, *, status=200, **changes):
    body = {
        "run_id": str(file.run.id),
        "revision": 0,
        "debt_ids": [],
        "release_status": "review",
        "release_evidence": None,
        "mca_override": "auto",
        **changes,
    }
    response = await file.api.put(f"{file.path}/{key}", json=body)
    assert response.status_code == status, response.text
    if status == 200:
        assert response.headers["cache-control"] == "private, no-store"
        return response.json()


async def test_many_to_many_links_and_explicit_release_evidence(file):
    data = await read(file)
    assert data["run_id"] == str(file.run.id)
    debts = {d["id"]: d for d in data["debts"]}
    assert debts.keys() == {file.mca_id, file.note_id}
    assert debts[file.mca_id] == {
        "id": file.mca_id,
        "lender": "Explicit debt",
        "is_mca": True,
        "balance": 530.25,
        "monthly": 50,
        "payoff": 520,
        "planned_payoff": False,
    }
    assert debts[file.note_id]["balance"] is None and not debts[file.note_id]["is_mca"]
    first, second = data["filings"]
    assert first["mca_signal"] == "unknown" and first["release_status"] == "review"
    assert second["mca_signal"] == "possible" and "collateral" in second["mca_reason"]
    key = first["filing_key"]
    links = [file.mca_id, file.note_id]
    updated = await save(file, key, debt_ids=links, release_status="planned")
    assert updated["filings"][0]["mca_signal"] == "possible"
    assert "Linked" in updated["filings"][0]["mca_reason"]
    await save(file, second["filing_key"], debt_ids=[file.note_id], mca_override="no")
    first, second = (await read(file))["filings"]
    assert first["revision"] == 1 and first["debt_ids"] == links
    assert second["debt_ids"] == [file.note_id] and second["mca_signal"] == "excluded"
    await save(file, key, status=409)  # Stale revision zero cannot unlink both debts.
    await save(
        file, key, revision=1, debt_ids=links, release_status="requested", mca_override="yes"
    )
    for invalid in (None, "    ", "x" * 501):
        await save(
            file, key, status=422, revision=2, release_status="confirmed", release_evidence=invalid
        )
    await save(
        file,
        key,
        revision=2,
        debt_ids=[file.mca_id],
        release_status="confirmed",
        release_evidence="  Termination #ABC  ",
        mca_override="yes",
    )
    result = (await read(file))["filings"][0]
    assert result["mca_signal"] == "confirmed" and result["revision"] == 3
    assert result["release_evidence"] == "Termination #ABC" and result["status"] == "open"
    await file.db.refresh(file.run)
    assert file.run.research == receipt(file.first, file.second)
    revisions = (
        await file.db.scalars(
            sa.select(MiddeskUccRevision)
            .where(MiddeskUccRevision.filing_key == key)
            .order_by(MiddeskUccRevision.revision)
        )
    ).all()
    assert [r.snapshot["tracking"]["release_status"] for r in revisions] == [
        "planned",
        "requested",
        "confirmed",
    ]
    assert all(r.recorded_by == file.user.id for r in revisions)


async def test_stable_after_refresh_and_schedule_changes(file):
    key = (await read(file))["filings"][0]["filing_key"]
    await save(file, key, debt_ids=[file.mca_id], release_status="requested")
    file.mca.balance = 75.50
    revised = {**file.first, "status": "closed", "secured_parties": ["New bank"]}
    file.run.research = receipt(file.second, revised)
    await file.db.commit()
    updated = await read(file)
    assert next(d for d in updated["debts"] if d["id"] == file.mca_id)["balance"] == 75.50
    row = updated["filings"][1]
    assert (
        row["status"] == "closed"
        and row["filing_key"] == key
        and row["release_status"] == "requested"
    )
    assert row["secured_parties"] == ["New bank"] and row["debt_ids"] == [file.mca_id]
    file.mca.status = "paid_off"
    await file.db.commit()
    data = await read(file)
    assert [d["id"] for d in data["debts"]] == [file.note_id]
    assert data["filings"][1]["debt_ids"] == [file.mca_id]
    await save(
        file, key, revision=1, debt_ids=[file.mca_id, file.note_id], release_status="requested"
    )
    await save(file, key, revision=2, debt_ids=[file.note_id])
    await save(file, key, revision=3, debt_ids=[file.mca_id], status=409)
    file.run.research = receipt(file.second)
    await file.db.commit()
    stale = (await read(file))["filings"][1]
    assert (
        not stale["current"] and stale["filing_key"] == key and stale["debt_ids"] == [file.note_id]
    )
    await save(file, key, revision=3, status=409)


@pytest.mark.parametrize("currency", ["USD", "CAD", None])
async def test_accepted_schedule_takes_precedence_without_mislabeling_foreign_amounts(
    file, currency
):
    family = FinancialFormFamily(
        id=uuid4(),
        profile_id=file.profile.id,
        kind="debt_schedule",
        identity_key="current",
        label="Accepted schedule",
        current_version_id=uuid4(),
    )
    identifier = str(uuid4())
    schedule = {
        "currency": currency,
        "debts": [
            {
                "id": identifier,
                "lender": "Reviewed advance",
                "debt_type": "mca",
                "monthly_payment": "50",
                "balance": "390.20",
                "payoff_amount": "375",
            }
        ],
    }
    version = FinancialFormVersion(
        id=family.current_version_id,
        family_id=family.id,
        version_number=1,
        schema_version="qc_ds.v2",
        body=schedule,
        key_facts={},
        body_sha256="a" * 64,
        source="original",
        status="original",
    )
    file.db.add_all([family, version])
    await file.db.commit()
    result = await read(file)
    assert len(result["debts"]) == 1
    debt = result["debts"][0]
    assert debt["id"] == f"row:{identifier}" and debt["is_mca"]
    expected = (390.20, 375, 50) if currency == "USD" else (None, None, None)
    assert (debt["balance"], debt["payoff"], debt["monthly"]) == expected
    key = result["filings"][0]["filing_key"]
    await save(file, key, debt_ids=[file.mca_id], status=409)
    updated = await save(file, key, debt_ids=[debt["id"]])
    assert updated["filings"][0]["mca_signal"] == "possible"


async def test_reject_unscoped_unknown_and_invalid_edits(file):
    key = (await read(file))["filings"][0]["filing_key"]
    await save(file, key, run_id=str(uuid4()), status=409)
    await save(file, "wrong-key", status=409)
    for bad in (file.foreign_id, file.draft_id, f"row:{uuid4()}"):
        await save(file, key, debt_ids=[bad], status=409)
    for body in (
        {"debt_ids": [file.note_id] * 2},
        {"revision": True},
        {"mca_override": "confirmed"},
        {"provider_status": "closed"},
        {"release_status": "done"},
    ):
        await save(file, key, **body, status=422)
    assert not await file.db.scalar(sa.select(MiddeskUccRevision))


async def test_no_guesses_on_missing_or_duplicate_filing_identity(file):
    key = (await read(file))["filings"][0]["filing_key"]
    await save(file, key, debt_ids=[file.note_id])
    file.run.research = receipt(
        file.first,
        {**file.first, "filing_number": "001-x"},
        {"filing_number": "001-X"},
        {"state": "GA"},
        {**file.first, "state": "GA"},
    )
    await file.db.commit()
    rows = (await read(file))["filings"]
    assert all(r["filing_key"] is None and r["debt_ids"] == [] for r in rows[:4])
    assert rows[4]["filing_key"] and rows[4]["filing_key"] != key
    assert not rows[5]["current"] and rows[5]["debt_ids"] == [file.note_id]
    await save(file, key, revision=1, status=409)


async def test_conservative_mca_matching(file):
    file.run.research = receipt(
        *[
            dict(state="FL", filing_number=str(index), secured_parties=[lender])
            for index, lender in enumerate(
                [
                    "Explicit debt",
                    "Explicit",
                    "Weekly loan",
                    "Advance Funding Co",
                    "As representative",
                ]
            )
        ]
    )
    await file.db.commit()
    rows = (await read(file))["filings"]
    assert [row["mca_signal"] for row in rows] == [
        "possible",
        "unknown",
        "unknown",
        "unknown",
        "unknown",
    ]
    assert "matches" in rows[0]["mca_reason"]
    file.mca.lender = "As representative"
    await file.db.commit()
    assert all(r["mca_signal"] == "unknown" for r in (await read(file))["filings"])


async def test_permissions_and_empty_states(file):
    key = (await read(file))["filings"][0]["filing_key"]
    file.user.role = Role.FIELD_REP
    assert (await file.api.get(file.path)).status_code == 403
    await save(file, key, status=403)
    file.user.role = Role.SUPER_ADMIN
    file.settings.middesk_verify_profile_ids = ""
    assert (await file.api.get(file.path)).status_code == 404
    await save(file, key, status=404)
    file.settings.middesk_verify_profile_ids = str(file.profile.id)
    file.settings.middesk_sandbox_profile_ids = str(file.profile.id)
    await save(file, key, status=404)
    file.settings.middesk_sandbox_profile_ids = ""
    file.linked.archived_at = datetime.now(UTC)
    await file.db.commit()
    await save(file, key, status=404)
    file.linked.archived_at = None
    file.run.research = {"ucc": {"status": "pending"}}
    await file.db.commit()
    empty = {"run_id": None, "filings": [], "debts": [], "planned_loans": []}
    assert await read(file) == empty
    await save(file, key, status=409)
    await file.db.delete(file.run)
    await file.db.commit()
    assert await read(file) == empty


async def test_only_included_active_saved_loans_and_explicit_settings(file):
    file.profile.financial_plan = {"retire": [file.note_id]}
    await file.db.commit()
    assert [d["id"] for d in (await read(file))["debts"] if d["planned_payoff"]] == [file.note_id]
    for key, value, status in [
        ("first", True, "active"),
        ("second", False, "active"),
        ("third", True, "retired"),
    ]:
        file.db.add(
            FundingProgramCatalog(
                name=key, program_key=key, public_slug=key, status=status, new_loan_ucc=value
            )
        )
    primary = loan("Included", program_key="first", debt_ids=[file.mca_id])
    excluded = loan("Alternative", included=False, program_key="first")
    declined = loan("Declined", program_key="second", debt_ids=[file.note_id])
    loans = [
        primary,
        excluded,
        declined,
        loan("No UCC", program_key="second"),
        loan("Retired", program_key="third"),
        loan("Custom"),
    ]
    snapshot = {
        "plan": plan(*loans)["plan"],
        "decisions": {
            declined["id"]: decision(declined, lender="declined")["decision"],
        },
    }
    file.db.add(
        FinancingPlanRevision(
            profile_id=file.profile.id, recorded_by=file.user.id, revision=1, snapshot=snapshot
        )
    )
    await file.db.commit()
    data = await read(file)
    assert {row["name"]: row["new_loan_ucc"] for row in data["planned_loans"]} == {
        "Included": True,
        "No UCC": False,
        "Retired": None,
        "Custom": None,
    }
    assert [d["id"] for d in data["debts"] if d["planned_payoff"]] == [file.mca_id]


def test_upgrade_and_downgrade_retain_existing_programs():
    path = Path(__file__).resolve().parents[2] / "alembic/versions/0338_ucc_tracking.py"
    spec = importlib.util.spec_from_file_location("ucc_migration", path)
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)
    with sa.create_engine("sqlite://").begin() as db:
        db.exec_driver_sql("CREATE TABLE funding_program_catalog (program_key TEXT PRIMARY KEY)")
        db.exec_driver_sql("INSERT INTO funding_program_catalog VALUES ('legacy')")
        migration.op = Operations(MigrationContext.configure(db))
        migration.upgrade()
        assert db.exec_driver_sql("SELECT * FROM funding_program_catalog").all() == [
            ("legacy", None)
        ]
        assert sa.inspect(db).has_table("middesk_ucc_revisions")
        migration.downgrade()
        assert db.exec_driver_sql("SELECT * FROM funding_program_catalog").all() == [("legacy",)]
        assert not sa.inspect(db).has_table("middesk_ucc_revisions")
