"""Opt-in PostgreSQL migration and concurrent posting test.

Set LOAN_PORTAL_TEST_PORT to a disposable local qc_test cluster. Predecessor
tables retain their ORM column types without unrelated foreign keys. Each
portal revision is executed exactly as shipped, including its constraints.
"""

import asyncio
import os
import pathlib
import runpy
import uuid
from contextlib import asynccontextmanager

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from app.dealer_os.models import DealerBusiness, DealerOwner
from app.models.application_offer_delivery import (
    ApplicationOfferDelivery,
    ApplicationOfferDeliveryItem,
)
from app.models.application_profile import ApplicationProfile
from app.models.bucket import BucketFile
from app.models.coverage_closing import CoverageClosing
from app.models.loan import Loan
from app.models.loan_collection import LoanCollectionPolicy, LoanLateFee
from app.models.loan_economics import ServicingClientCredit
from app.models.loan_portal import LoanTransferInstructions
from app.models.payments import (
    AchMandate,
    PaymentInstallment,
    PaymentRefund,
    PaymentTransfer,
    PrivateFundingPaymentPlan,
    ServicingManualPayment,
)
from app.models.production_package import (
    ProductionPackage,
    ProductionPackageRevision,
    ProductionTermSheet,
)
from app.models.public_underwriting_intake import PublicUnderwritingIntake
from app.models.servicing_contract import ServicingContract
from app.services import loan_transfer_instructions
from app.tests import test_loan_portal_api as cases


def setup(conn, schema):
    meta = sa.MetaData()
    for model in (
        cases.User,
        cases.Client,
        cases.UserProductAccess,
        ApplicationProfile,
        PublicUnderwritingIntake,
        Loan,
        DealerBusiness,
        DealerOwner,
        CoverageClosing,
        cases.ServicingInstallment,
        PaymentTransfer,
        PaymentInstallment,
        PaymentRefund,
        AchMandate,
        PrivateFundingPaymentPlan,
        ServicingManualPayment,
        BucketFile,
        ServicingClientCredit,
        LoanCollectionPolicy,
        LoanLateFee,
        ProductionPackage,
        ProductionPackageRevision,
        ProductionTermSheet,
        ServicingContract,
        ApplicationOfferDelivery,
        ApplicationOfferDeliveryItem,
    ):
        old = model.__table__
        sa.Table(
            old.name,
            meta,
            *(
                sa.Column(
                    c.name,
                    c.type,
                    primary_key=c.primary_key,
                    nullable=True,
                    server_default=c.server_default,
                )
                for c in old.columns
            ),
        )
    conn.execute(sa.text(f"create schema {schema}"))
    conn.execute(sa.text(f"set search_path to {schema}"))
    meta.create_all(conn)
    conn.execute(
        sa.text(
            "ALTER TABLE user_product_access ADD CONSTRAINT ck_user_product_access_product CHECK(product IN ('funding','audit'))"
        )
    )
    with Operations.context(MigrationContext.configure(conn)):
        for revision in (
            "0348_loan_portal_access",
            "0349_loan_portal_payments",
            "0350_loan_wire_reports",
            "0355_transfer_instructions",
            "0356_customer_doc_release",
        ):
            m = runpy.run_path(str(pathlib.Path("alembic/versions") / f"{revision}.py"))
            m["upgrade"]()


pytestmark = pytest.mark.skipif(
    not os.getenv("LOAN_PORTAL_TEST_PORT"), reason="Requires disposable localhost PostgreSQL"
)


@asynccontextmanager
async def migrated_database():
    schema = "local_loan_" + uuid.uuid4().hex
    port = int(os.environ["LOAN_PORTAL_TEST_PORT"])
    engine = create_async_engine(
        sa.URL.create(
            "postgresql+asyncpg", username="qc_test",
            password=os.getenv("LOAN_PORTAL_TEST_PASSWORD"), host="127.0.0.1", port=port,
            database=os.getenv("LOAN_PORTAL_TEST_DATABASE", "postgres"),
        ),
        connect_args={"server_settings": {"search_path": schema}, "timeout": 6},
    )
    try:
        async with engine.begin() as conn:
            await conn.run_sync(setup, schema)
        yield engine
    finally:
        try:
            async with engine.begin() as conn:
                assert schema.startswith("local_loan_") and schema[11:].isalnum()
                await conn.execute(sa.text(f"drop schema if exists {schema} cascade"))
        finally:
            await engine.dispose()


async def test_concurrent_review_on_migrated_schema():
    async with migrated_database() as engine:
        async with AsyncSession(engine, expire_on_commit=False) as db, context(db) as p:
            await cases.policy(p)
            form = cases.data()
            first, second = await asyncio.gather(cases.send(p, form), cases.send(p, form))
            assert first["id"] == second["id"]

            staff = await cases.current(p)
            url = p.review + "/reports/" + staff["id"] + "/review"
            r = await asyncio.gather(
                *(p.api.post(url, data=cases.confirmation(staff)) for i in range(2))
            )

            assert sorted(i.status_code for i in r) == [200, 409]
            p.user = p.customer
            output = (await p.api.get(p.path)).json()
            assert output["next_due_cents"] == 50000, output
            assert len(output["history"]) == 1 and output["history"][0]["credited_cents"] == 100000
            assert (await p.api.get(output["history"][0]["receipt_path"])).content.startswith(
                b"%PDF"
            )


async def test_instruction_publish_race_rejects_stale_version_per_loan(monkeypatch):
    # An isolated in-memory fixture key prevents any file key/provider lookup.
    cipher = AESGCM(AESGCM.generate_key(bit_length=256))
    monkeypatch.setattr(loan_transfer_instructions.secure_ssns, "_file_cipher", lambda *a, **kw: cipher)
    async with migrated_database() as engine:
        async with AsyncSession(engine, expire_on_commit=False) as db, context(db) as p:
            p.user = p.staff
            url = p.review + "/instructions"
            drafts = [dict(version=0, reporting_enabled=True, verified=True,
                           wire=f"Synthetic bank directions {name}", ach=None) for name in ("A", "B")]
            responses = await asyncio.gather(*(p.api.put(url, json=draft) for draft in drafts))
            assert sorted(response.status_code for response in responses) == [200, 409]
            winner = next(response.json() for response in responses if response.status_code == 200)
            saved = (await p.api.get(url)).json()
            assert saved["version"] == 1 and saved["wire"] == winner["wire"]
            assert await db.scalar(sa.select(sa.func.count()).select_from(LoanTransferInstructions)) == 1

            # The stale editor cannot overwrite the winner, while another loan
            # has its own version sequence and starts at zero independently.
            assert (await p.api.put(url, json=drafts[0])).status_code == 409
            sibling = await p.api.put(f"/loan-portal/staff/{p.other.id}/instructions", json=drafts[1])
            assert sibling.status_code == 200 and sibling.json()["version"] == 1
            next_draft = {**drafts[0], "version": 1, "wire": "Synthetic reviewed revision"}
            assert (await p.api.put(url, json=next_draft)).json()["version"] == 2
            p.user = p.customer
            customer = await p.api.get(p.path + "/instructions")
            assert customer.status_code == 200 and customer.json()["wire"] == next_draft["wire"]
            assert customer.headers["cache-control"] == "private, no-store"
            assert (await p.api.get(f"/loan-portal/loans/{p.other.id}/instructions")).status_code == 404


async def test_document_release_migration_defaults_private_and_enforces_unique_facility_key():
    async with migrated_database() as engine:
        async with AsyncSession(engine, expire_on_commit=False) as db, context(db) as p:
            statement = sa.text("""
                INSERT INTO loan_customer_document_releases
                    (id, facility_id, document_key, source_version, source_sha256, reviewed_by_user_id, reviewed_at)
                VALUES (:id, :facility, :key, :version, :sha, :actor, now()) RETURNING shared
            """)
            values = dict(id=uuid.uuid4(), facility=p.loan.id, key="agreement", version="1", sha="a" * 64, actor=p.staff.id)
            assert (await db.execute(statement, values)).scalar_one() is False
            with pytest.raises(sa.exc.IntegrityError):
                async with db.begin_nested():
                    await db.execute(statement, {**values, "id": uuid.uuid4(), "version": "2"})
            with pytest.raises(sa.exc.IntegrityError):
                async with db.begin_nested():
                    await db.execute(statement, {**values, "id": uuid.uuid4(), "facility": uuid.uuid4()})
            assert (await db.execute(statement, {**values, "id": uuid.uuid4(), "facility": p.other.id})).scalar_one() is False


@asynccontextmanager
async def context(db):
    with pytest.MonkeyPatch.context() as m:
        async with asynccontextmanager(cases.portal.__wrapped__)(db, m) as p:
            yield p
