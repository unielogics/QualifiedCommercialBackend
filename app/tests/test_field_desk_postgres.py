"""Real migration and competing requests in a private, disposable PostgreSQL cluster."""
import asyncio
import os
import runpy
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations
from fastapi import Response
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.dealer_os import field_desk_router as routes
from app.dealer_os.models import DealerRepCompany, DealerRepContact, DealerRepContactAssignment
from app.dealer_os.services import prospects
from app.enums import Role
from app.models.dealer_prospect import DealerProspect, DealerProspectActivity
from app.models.field_desk_handoff import FieldDeskHandoff
from app.models.public_underwriting_intake import PublicUnderwritingIntake
from app.models.user import User
from app.models.user_access import UserProductAccess
from app.tests.test_concierge_postgres import socket_dir  # noqa: F401

pytestmark = pytest.mark.skipif(os.getenv("QC_TEST_PRIVATE_POSTGRES") != "1", reason="private PostgreSQL disabled")


def schema(connection):
    metadata = sa.MetaData()
    for model in (User, UserProductAccess, DealerProspect, DealerProspectActivity, DealerRepCompany,
                  DealerRepContact, DealerRepContactAssignment, PublicUnderwritingIntake):
        sa.Table(model.__tablename__, metadata, *(sa.Column(c.name, c.type, primary_key=c.primary_key,
                 server_default=c.server_default) for c in model.__table__.columns))
    metadata.create_all(connection)
    migration = runpy.run_path(str(Path(__file__).resolve().parents[2] / "alembic/versions/0347_field_desk_handoffs.py"))
    with Operations.context(MigrationContext.configure(connection)):
        migration["upgrade"]()
        assert FieldDeskHandoff.__tablename__ in sa.inspect(connection).get_table_names()
        repeat = runpy.run_path(str(Path(__file__).resolve().parents[2] / "alembic/versions/0353_field_repeat_requests.py"))
        repeat["upgrade"]()
        assert any(idx["name"] == "uq_field_handoff_pending" and idx["unique"]
                   for idx in sa.inspect(connection).get_indexes(FieldDeskHandoff.__tablename__))
        repeat["downgrade"]()
        migration["downgrade"]()
        assert FieldDeskHandoff.__tablename__ not in sa.inspect(connection).get_table_names()
        migration["upgrade"]()
        repeat["upgrade"]()
    assert {c["name"] for c in sa.inspect(connection).get_columns(FieldDeskHandoff.__tablename__)} == set(FieldDeskHandoff.__table__.columns.keys())


async def test_migration_and_concurrent_same_request(socket_dir, monkeypatch):  # noqa: F811
    engine = create_async_engine(sa.URL.create("postgresql+asyncpg", username="qc_test", database="postgres"),
        connect_args={"host": socket_dir, "port": 5432, "command_timeout": 12, "server_settings": {"lock_timeout": "8s"}})
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    settings = SimpleNamespace(ultraflex_staged_enabled=True, dealer_prospect_pipeline_enabled=True,
                               resource_marketing_url="https://qualifiedcommercial.com")
    monkeypatch.setattr(routes, "get_settings", lambda: settings)
    monkeypatch.setattr(prospects, "get_settings", lambda: settings)
    try:
        async with engine.begin() as connection:
            await connection.run_sync(schema)
        actor_id, prospect_id, company_id, contact_id = (uuid4() for _ in range(4))
        async with sessions.begin() as db:
            db.add_all([
                User(id=actor_id, clerk_id="fixture", email="rep@example.com", name="Taylor Reed",
                     role=Role.FIELD_REP, dealer_prospect_pipeline_enabled=True, account_status="active"),
                DealerRepCompany(id=company_id, name="Fixture Workshop"),
                DealerRepContact(id=contact_id, full_name="Avery Reed", email="avery@example.com", phone_e164="+12025550147"),
                DealerProspect(id=prospect_id, owner_user_id=actor_id, company_id=company_id,
                    primary_contact_id=contact_id, stage_definition_id=uuid4(), lead_type="main_street",
                    dealer_name_normalized="fixture workshop", email_normalized="avery@example.com", phone_normalized="+12025550147"),
            ])
        payload = routes.StartVisit(request_id=uuid4(), prospect_id=prospect_id, business_name="Fixture Workshop",
            contact_name="Avery Reed", email="avery@example.com", phone="+12025550147", amount=100000, permission_to_record=True)
        async def request():
            async with sessions() as db:
                actor = await db.get(User, actor_id)
                result = await routes.start_visit(payload, actor, db, Response())
                await db.commit()
                return result["id"]
        results = await asyncio.gather(request(), request(), request())
        assert len(set(results)) == 1
        async with sessions() as db:
            assert await db.scalar(sa.select(sa.func.count()).select_from(FieldDeskHandoff)) == 1
            assert await db.scalar(sa.select(sa.func.count()).select_from(DealerProspectActivity)) == 1
            assert await db.scalar(sa.select(sa.func.count()).select_from(PublicUnderwritingIntake)) == 0
    finally:
        await engine.dispose()
