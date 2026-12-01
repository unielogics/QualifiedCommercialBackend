from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy.exc import SQLAlchemyError

from app.db import get_db
from app.deps import get_current_user
from app.enums import Role
from app.routers.funding_programs import admin_router
from app.schemas.funding_program import PublicFundingProgramCatalogItem
from app.services import working_capital_import as imports
from app.tests.quidity_policy_fixture import sample_metadata


def example():
    return {
        "format_version": 1,
        "catalog": {"program_key": imports.PROGRAM_KEY, "public_slug": "test-program", "name": "Sample program",
                    "scopes": [{"vertical": "main_street", "scope_key": "default"}], "confirmed": True},
        "criteria": {"name": "Sample program", "description": "Staff review.", "confirmed": True,
                     "rules": {"fit": {"all": [{"field": "quidity_annual_revenue", "op": "gte", "value": 1000}]},
                               "private_working_capital": sample_metadata()},
                     "requirements": [{"requirement_key": "test_review", "label": "Staff check",
                                       "visibility": ["underwriter"]}]},
        "commercial_terms": {"source_reference": "Confidential sample source", "disclosures": ["Private sample text"],
                             "confirmed": True},
    }


def matching_rows(raw):
    upload = imports.PrivateProgramImport.model_validate(raw)
    catalog = SimpleNamespace(id=uuid4(), **upload.catalog.model_dump(exclude={"scopes", "confirmed"}))
    criteria = SimpleNamespace(id=uuid4(), version=1, name=upload.criteria.name, description=upload.criteria.description,
                               rules=upload.criteria.rules)
    terms = SimpleNamespace(id=uuid4(), version=1, **upload.commercial_terms.model_dump())
    return catalog, criteria, terms, upload.catalog.scopes, upload.criteria.requirements


@pytest.fixture
def workspace(monkeypatch):
    db = SimpleNamespace(flush=AsyncMock(), commit=AsyncMock(), rollback=AsyncMock())
    app = FastAPI()
    app.include_router(admin_router, prefix="/api/v1")
    # Async dependencies avoid consuming the thread pool during in-process route checks.
    async def actor():
        return SimpleNamespace(id=uuid4(), role=Role.SUPER_ADMIN)

    async def session():
        return db

    app.dependency_overrides[get_current_user] = actor
    app.dependency_overrides[get_db] = session
    calls = {}
    for name in ("create_program", "update_program", "create_version", "publish_version",
                 "create_commercial_terms", "publish_commercial_terms", "public_catalog"):
        calls[name] = AsyncMock(return_value=SimpleNamespace(id=uuid4(), version=1))
        monkeypatch.setattr(imports if name == "public_catalog" else imports.funding_programs, name, calls[name])
    calls["public_catalog"].return_value = [PublicFundingProgramCatalogItem(
        program_key=imports.PROGRAM_KEY, public_slug="test-program", name="Sample program", display_order=100,
        verticals=["main_street"],
    )]
    current = AsyncMock(return_value=(None, None, None, [], []))
    monkeypatch.setattr(imports, "_current", current)
    return app, db, current, calls


ENDPOINT = "/api/v1/admin/funding-programs/private-import"


def confirm(preview):
    return {
        "publish": "true", "create_only": "true", "expected_criteria_version": preview["criteria_version"],
        "expected_terms_version": preview["terms_version"], "expected_digest": preview["digest"],
        "expected_catalog_digest": preview["catalog_digest"],
    }


@pytest.mark.asyncio
async def test_preview_publish_and_exact_replay(workspace):
    app, db, current, calls = workspace
    raw = example()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        preview = await client.post(ENDPOINT, json=raw)
        assert preview.status_code == 200, preview.text
        p = preview.json()
        assert (p["criteria_version"], p["terms_version"], p["scope_count"], p["rule_count"], p["requirement_count"]) == (0, 0, 1, 1, 1)
        assert not p["published"] and p["changed"] and not p["exists"]
        assert p["digest"] == imports.digest(dict(reversed(raw.items())))
        assert "Confidential" not in preview.text
        db.rollback.assert_awaited_once()
        db.commit.assert_not_awaited()
        committed = await client.post(ENDPOINT, params=confirm(p), json=raw)
        assert committed.status_code == 200, committed.text
        assert committed.json()["criteria_version"] == committed.json()["terms_version"] == 1
        assert committed.json()["published"] and committed.json()["changed"]
        db.commit.assert_awaited_once()

        current.return_value = matching_rows(raw)
        for method in calls.values():
            method.reset_mock()
        retry = await client.post(ENDPOINT, params=confirm(p), json=raw)
        assert retry.status_code == 200, retry.text
        assert retry.json()["exists"] and not retry.json()["changed"]
        assert retry.json()["catalog_digest"] == committed.json()["catalog_digest"]
        for key in ("create_program", "create_version", "create_commercial_terms"):
            calls[key].assert_not_awaited()


@pytest.mark.asyncio
async def test_scopes_can_be_corrected_without_duplicate_criteria_or_terms(workspace):
    app, db, current, calls = workspace
    raw = example()
    current.return_value = matching_rows(raw)
    corrected = deepcopy(raw)
    corrected["catalog"]["scopes"][0]["excluded_naics_prefixes"] = ["11"]
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post(ENDPOINT, json=corrected)
        assert response.status_code == 200, response.text
        p = response.json()
        assert p["catalog_changed"] and not p["criteria_changed"] and not p["commercial_terms_changed"]
        calls["update_program"].reset_mock()
        blocked = await client.post(ENDPOINT, json=corrected, params=confirm(p))
        assert blocked.status_code == 409
        replacement = confirm(p) | {"create_only": "false"}
        stale = await client.post(ENDPOINT, json=corrected, params=replacement | {"expected_catalog_digest": "a" * 64})
        assert stale.status_code == 409
        stale = await client.post(ENDPOINT, json=corrected, params=replacement | {"expected_terms_version": 2})
        assert stale.status_code == 409
        altered = await client.post(ENDPOINT, json=raw, params=replacement)
        assert altered.status_code == 409
        calls["update_program"].assert_not_awaited()
        committed = await client.post(ENDPOINT, json=corrected, params=replacement)
        assert committed.status_code == 200, committed.text
        assert calls["update_program"].await_args.args[2].scopes[0].excluded_naics_prefixes == ["11"]
        calls["create_version"].assert_not_awaited()
        calls["create_commercial_terms"].assert_not_awaited()
        db.commit.assert_awaited_once()


@pytest.mark.asyncio
async def test_rolls_back_partial_failure_and_projection_leak(workspace):
    app, db, current, calls = workspace
    raw = example()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        p = (await client.post(ENDPOINT, json=raw)).json()
        calls["publish_commercial_terms"].side_effect = SQLAlchemyError("Confidential sample source")
        failed = await client.post(ENDPOINT, json=raw, params=confirm(p))
        assert failed.status_code == 500 and "Confidential" not in failed.text
        assert calls["publish_version"].await_count == 2
        calls["publish_commercial_terms"].side_effect = None
        calls["public_catalog"].return_value[0].short_description = raw["commercial_terms"]["source_reference"]
        leaked = await client.post(ENDPOINT, json=raw, params=confirm(p))
        assert leaked.status_code == 409 and "Confidential" not in leaked.text
        db.commit.assert_not_awaited()
        assert db.rollback.await_count == 3


@pytest.mark.asyncio
async def test_staff_only_validation_size_and_redacted_errors(workspace):
    app, db, current, calls = workspace
    raw = example()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        bad = deepcopy(raw)
        bad["criteria"]["rules"]["private_working_capital"] = {}
        bad["criteria"]["requirements"][0]["visibility"] = ["borrower"]
        assert (await client.post(ENDPOINT, json=bad)).status_code == 422
        bad["criteria"]["rules"] = raw["criteria"]["rules"]
        assert (await client.post(ENDPOINT, json=bad)).status_code == 422
        response = await client.post(ENDPOINT, json=raw | {"Confidential sample source": "internal"})
        assert response.status_code == 422 and "Confidential" not in response.text
        assert (await client.post(ENDPOINT, content=b"a" * (imports.MAX_IMPORT_BYTES + 1))).status_code == 413
        async def broker():
            return SimpleNamespace(role=Role.BROKER)
        app.dependency_overrides[get_current_user] = broker
        assert (await client.post(ENDPOINT, json=raw)).status_code == 403
        current.assert_not_awaited()
        db.commit.assert_not_awaited()
