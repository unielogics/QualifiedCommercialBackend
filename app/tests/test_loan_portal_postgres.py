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
from app.models.payments import (
    AchMandate,
    PaymentInstallment,
    PaymentRefund,
    PaymentTransfer,
    PrivateFundingPaymentPlan,
    ServicingManualPayment,
)
from app.models.production_package import ProductionPackage, ProductionPackageRevision
from app.models.public_underwriting_intake import PublicUnderwritingIntake
from app.models.servicing_contract import ServicingContract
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
        ):
            m = runpy.run_path(str(pathlib.Path("alembic/versions") / f"{revision}.py"))
            m["upgrade"]()


@pytest.mark.skipif(
    not os.getenv("LOAN_PORTAL_TEST_PORT"), reason="Requires disposable localhost PostgreSQL"
)
async def test_concurrent_review_on_migrated_schema():
    schema = "local_loan_" + uuid.uuid4().hex
    port = int(os.environ["LOAN_PORTAL_TEST_PORT"])
    engine = create_async_engine(
        f"postgresql+asyncpg://qc_test@127.0.0.1:{port}/postgres",
        connect_args={"server_settings": {"search_path": schema}, "timeout": 6},
    )
    async with engine.begin() as conn:
        await conn.run_sync(setup, schema)
    try:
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

    finally:
        async with engine.begin() as conn:
            assert schema.startswith("local_loan_")
            await conn.execute(sa.text(f"drop schema {schema} cascade"))
        await engine.dispose()


@asynccontextmanager
async def context(db):
    with pytest.MonkeyPatch.context() as m:
        async with asynccontextmanager(cases.portal.__wrapped__)(db, m) as p:
            yield p
