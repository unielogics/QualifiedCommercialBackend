from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
from fastapi import HTTPException
from pydantic import ValidationError

from app.enums import Role
from app.models.application_profile import ApplicationExtractedFact
from app.models.public_underwriting_intake import PublicUnderwritingIntake
from app.routers import application_profiles as router
from app.schemas.business_ein import BusinessEinPatch, BusinessEinRead
from app.services import application_profiles as profiles
from app.services import business_ein as service


def result(rows):
    return SimpleNamespace(scalars=lambda: SimpleNamespace(all=lambda: rows))


def profile(**changes):
    return SimpleNamespace(id=uuid4(), intake_id=None, dealer_id=None, primary_bucket_id=None, **changes)


def test_patch_requires_an_explicit_ein_and_forbids_other_identifiers():
    for payload in ({}, {"ein": "123-45-6789"}, {"ein": "000000000"}, {"ein": "00-0000000"}, {"ein": 123456789}, {"ein": "123456789", "tax_id": "123456789"}):
        with pytest.raises(ValidationError):
            BusinessEinPatch.model_validate(payload)
    assert BusinessEinPatch(ein="123456789").ein == "12-3456789"
    assert BusinessEinPatch(ein="").ein is None
    assert BusinessEinPatch(ein=None).ein is None


@pytest.mark.asyncio
async def test_get_loads_existing_authorized_profile_without_committing_or_resolving(monkeypatch):
    row = profile()
    actor, db = SimpleNamespace(role=Role.SUPER_ADMIN), SimpleNamespace(commit=AsyncMock())
    load = AsyncMock(return_value=row)
    read = AsyncMock(return_value=BusinessEinRead(ein="12-3456789", source="file"))
    monkeypatch.setattr(profiles, "load_profile", load)
    monkeypatch.setattr(profiles, "resolve_profile", AsyncMock(side_effect=AssertionError("GET must not resolve")))
    monkeypatch.setattr(service, "read", read)
    output = await router.get_business_ein(row.id, actor, db)
    assert output.ein == "12-3456789"
    load.assert_awaited_once_with(db, row.id, actor)
    read.assert_awaited_once_with(db, row)
    db.commit.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("role", [Role.SUPER_ADMIN, Role.LOAN_EXEC])
async def test_patch_staff_roles_save_only_the_supplied_ein_and_commit(monkeypatch, role):
    row, actor = profile(), SimpleNamespace(id=uuid4(), role=role)
    db = SimpleNamespace(commit=AsyncMock())
    load = AsyncMock(return_value=row)
    save = AsyncMock(return_value=BusinessEinRead(ein="12-3456789", source="manual"))
    monkeypatch.setattr(profiles, "load_profile", load)
    monkeypatch.setattr(service, "save", save)
    output = await router.patch_business_ein(row.id, BusinessEinPatch(ein="123456789"), actor, db)
    save.assert_awaited_once_with(db, row, actor, "12-3456789")
    db.commit.assert_awaited_once()
    assert output.source == "manual"


@pytest.mark.asyncio
async def test_patch_rejects_non_underwriting_actor_before_loading_or_saving(monkeypatch):
    load = AsyncMock()
    save = AsyncMock()
    monkeypatch.setattr(profiles, "load_profile", load)
    monkeypatch.setattr(service, "save", save)
    with pytest.raises(HTTPException) as caught:
        await router.patch_business_ein(uuid4(), BusinessEinPatch(ein=None), SimpleNamespace(role=Role.BROKER), SimpleNamespace())
    assert caught.value.status_code == 403
    load.assert_not_awaited()
    save.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("value", [None, "123456789"])
async def test_save_locks_profile_retains_old_fact_and_audits_without_identifier(monkeypatch, value):
    old = SimpleNamespace(status="accepted")
    db = SimpleNamespace(refresh=AsyncMock(), execute=AsyncMock(return_value=result([old])), add=Mock(), flush=AsyncMock())
    row, actor = profile(), SimpleNamespace(id=uuid4())
    audit = AsyncMock()
    monkeypatch.setattr(profiles, "log_profile_action", audit)
    output = await service.save(db, row, actor, value)
    db.refresh.assert_awaited_once_with(row, with_for_update=True)
    assert db.execute.call_args.args[0]._for_update_arg is not None
    assert old.status == "superseded"
    saved = db.add.call_args.args[0]
    assert isinstance(saved, ApplicationExtractedFact)
    assert saved.profile_id == row.id and saved.field_key == "business_ein"
    assert saved.value == {"value": output.ein}
    assert saved.source_file_id is None and saved.source_analysis_id is None
    assert saved.status == "accepted" and saved.extraction_method == "staff_manual"
    assert saved.reviewed_by_user_id == actor.id and saved.reviewed_at is not None
    assert output.source == "manual"
    assert "12-3456789" not in str(audit.call_args)
    db.flush.assert_awaited_once()


@pytest.mark.asyncio
async def test_manual_clear_short_circuits_all_application_and_evidence_reads(monkeypatch):
    manual = SimpleNamespace(field_key="business_ein", extraction_method="staff_manual", status="accepted", value={"value": None})
    monkeypatch.setattr(service, "_manual_facts", AsyncMock(return_value=[manual]))
    application = AsyncMock(side_effect=AssertionError("Manual clear must win"))
    monkeypatch.setattr(service, "_application_ein", application)
    output = await service.read(SimpleNamespace(), profile())
    assert output.ein is None and output.source == "manual" and not output.conflict
    application.assert_not_awaited()


@pytest.mark.asyncio
async def test_existing_client_application_ein_is_used_before_source_projection():
    form = SimpleNamespace(answers={"entity.ein": "123456789"})
    db = SimpleNamespace(execute=AsyncMock(return_value=SimpleNamespace(scalar_one_or_none=lambda: form)))
    output = await service._application_ein(db, profile(), "Example Fabrication LLC")
    assert output.ein == "12-3456789" and output.source == "manual"
    assert output.source_label == "Application business information"


@pytest.mark.asyncio
async def test_existing_intake_desk_clear_has_presence_precedence():
    row = profile()
    row.intake_id = uuid4()
    intake = SimpleNamespace(intake_state={"desk_facts": {"business_ein": None}})
    db = SimpleNamespace(get=AsyncMock(return_value=intake), execute=AsyncMock())
    output = await service._application_ein(db, row, "Example Fabrication LLC")
    db.get.assert_awaited_once_with(PublicUnderwritingIntake, row.intake_id)
    db.execute.assert_not_awaited()
    assert output.ein is None and output.source == "manual"


@pytest.mark.asyncio
@pytest.mark.parametrize("name,expected", [("Example Fabrication, L.L.C.", "12-3456789"), ("Other Fabrication LLC", None)])
async def test_existing_dealer_ein_requires_the_current_business(name, expected):
    row = profile()
    row.dealer_id = uuid4()
    db = SimpleNamespace(get=AsyncMock(return_value=SimpleNamespace(legal_name=name, ein="123456789")),
        execute=AsyncMock(return_value=SimpleNamespace(scalar_one_or_none=lambda: None)))
    output = await service._application_ein(db, row, "Example Fabrication LLC")
    assert (output.ein if output else None) == expected


def test_ein_routes_are_registered_for_existing_profiles():
    routes = {(route.path, method) for route in router.router.routes for method in route.methods}
    for method in ("GET", "PATCH"):
        assert ("/application-profiles/{profile_id}/business-ein", method) in routes


@pytest.mark.asyncio
@pytest.mark.parametrize("association_status,expected", [("denied", None), ("stale", None), ("matched", "12-3456789")])
async def test_read_batches_current_associations_and_excludes_denied_or_stale_sources(monkeypatch, association_status, expected):
    from app.services import document_associations, financial_workspace

    row = profile()
    file = SimpleNamespace(id=uuid4(), file_name="Fictional return.pdf", content_hash="a" * 64,
        deleted_at=None, status="uploaded", document_version_status="current", is_current_document_version=True)
    analysis = SimpleNamespace(bucket_file_id=file.id, content_hash=file.content_hash, status="completed",
        analysis={"business_identity": {"legal_name": "Example Fabrication LLC", "ein": "12-3456789"}})
    db = SimpleNamespace(execute=AsyncMock(return_value=result([analysis])), commit=AsyncMock(), add=Mock(), flush=AsyncMock())
    monkeypatch.setattr(service, "_manual_facts", AsyncMock(return_value=[]))
    monkeypatch.setattr(service, "_application_ein", AsyncMock(return_value=None))
    monkeypatch.setattr(document_associations, "expected_business", AsyncMock(return_value="Example Fabrication LLC"))
    monkeypatch.setattr(financial_workspace, "source_files_for_profile", AsyncMock(return_value=[file]))
    monkeypatch.setattr(financial_workspace, "filter_current_files", AsyncMock(return_value=[file]))
    context = AsyncMock(return_value={str(file.id): {"status": association_status}})
    monkeypatch.setattr(document_associations, "load_context", context)
    output = await service.read(db, row)
    assert output.ein == expected
    context.assert_awaited_once_with(db, row, [file], {file.id: analysis}, expected_entity="Example Fabrication LLC")
    db.commit.assert_not_awaited()
    db.flush.assert_not_awaited()
    db.add.assert_not_called()
