"""Real ORM and routes for authorized staging without premature client creation."""
import hashlib
import struct
from datetime import timedelta
from io import BytesIO
from time import perf_counter
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID, uuid4
from zipfile import ZipFile

import httpx
import pytest
from fastapi import FastAPI, HTTPException
from pydantic import ValidationError
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.requests import Request

from app.config import Settings
from app.db import get_db
from app.deps import get_current_user
from app.enums import Role
from app.models.application_profile import ApplicationExtractedFact, ApplicationProfile
from app.models.bucket import Bucket, BucketFile
from app.models.client import Client
from app.models.public_underwriting_intake import PublicUnderwritingIntake as Intake
from app.models.tax_partner_application import (
    TaxPartnerApplicationDraft as Draft,
)
from app.models.tax_partner_application import (
    TaxPartnerApplicationEvent as Event,
)
from app.models.tax_partner_application import (
    TaxPartnerConsent as Consent,
)
from app.models.tax_partner_application import (
    TaxPartnerStagedFile as File,
)
from app.routers.tax_partner_applications import router
from app.schemas.tax_partner_application import (
    ConsentReview,
    DraftBusinessPrefill,
    DraftCreate,
    DraftPatch,
    DraftSubmit,
    FileUpload,
    ProfileConsent,
    SourceReview,
)
from app.services import middesk_prefill, middesk_prefill_cache
from app.services import tax_partner_applications as service
from app.services.main_street_programs import (
    MAIN_STREET_INDUSTRIES,
    MAIN_STREET_INTENTS,
    intent_kind,
)
from app.tests.test_partner_workspace import compensated_file, firm, person
from app.tests.test_partner_workspace import db as db
from app.tests.test_partner_workspace import template_database as template_database


def authority(**changes):
    return {"consent_version": "tax-migration-evidence-v1", "purpose": "Prepare this client's requested financing application",
        "recipient": "Qualified Commercial underwriting", "scopes": ["view_financial_documents", "upload_financial_documents", "prepare_financial_forms", "submit_to_qc"],
        "source_reference": "Signed client engagement authorization retained by the firm", "consent_obtained_at": (service.now() - timedelta(days=1)).isoformat(),
        "expires_at": (service.now() + timedelta(days=30)).isoformat(), "data_categories": ["Business financial statements", "Tax returns"],
        "tax_information_included": True, "tax_consent_reference": "Specific signed use and disclosure consent in firm records",
        "use_authorized": True, "disclosure_authorized": True, "attested": True, "jurisdiction": "FL", **changes}


def fields():
    return {"variant": "main_street", "business_name": "Synthetic Client Business", "business_street": "123 Example Street",
        "business_city": "Orlando", "business_state": "FL", "business_zip": "32801", "business_website": "N/A",
        "business_description": "Provides documented business consulting services", "industry": next(iter(MAIN_STREET_INDUSTRIES)),
        "intent": next(key for key in MAIN_STREET_INTENTS if intent_kind(key) == "lending"),
        "requested_amount": 50000, "loan_purpose": "Working capital"}


async def setup_draft(db, *, complete_fields=True, company=None):
    if company is None:
        company = await firm(db, "Synthetic migration firm " + uuid4().hex)
    partner = await person(db, company, admin=True)
    body = DraftCreate(idempotency_key=uuid4(), client={"full_name": "Synthetic Client", "email": f"{uuid4().hex}@example.com",
        "phone": "+14075551212", "business_name": "Synthetic Client Business"}, authority=authority(), fields=fields() if complete_fields else {})
    read = await service.create(db, partner, body)
    await db.commit()
    return SimpleNamespace(company=company, partner=partner, read=read, id=read["id"], body=body)


def client(db, actor):
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_db] = lambda: db
    app.dependency_overrides[get_current_user] = lambda: actor
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")


async def add_source(db, setup, monkeypatch, *, name="Financial statement.pdf", analysis=None):
    monkeypatch.setattr(service.storage, "upload_url", lambda *_: ("https://upload.example.test/object", {"Content-Type": "application/pdf"}))
    raw = b"Synthetic sealed source"
    request = FileUpload(idempotency_key=uuid4(), file_name=name, content_type="application/pdf", size_bytes=len(raw))
    init = await service.upload_init(db, setup.partner, setup.id, request)
    async def seal(file):
        return "immutable/" + str(file.id), "storage-version-1", hashlib.sha256(raw).hexdigest(), raw
    monkeypatch.setattr(service.storage, "seal", seal)
    monkeypatch.setattr(service.storage, "read", AsyncMock(return_value=raw))
    read = await service.complete(db, setup.partner, setup.id, init["file_id"])
    if analysis is not None:
        file = await db.get(File, init["file_id"])
        file.analysis, file.analysis_status = analysis, "completed"
        await db.flush()
    return init, request, read


async def review(db, setup, ids):
    current = await service.read(db, setup.partner, setup.id)
    return await service.review_sources(db, setup.partner, setup.id, SourceReview(expected_revision=current["revision"],
        reviewed_file_ids=ids, excluded_file_ids=[], same_client_confirmed=True, reason="Compared each source to this exact intended client"))


async def test_draft_authority_is_required_before_any_client_or_cloud_transfer(db, monkeypatch):
    setup = await setup_draft(db)
    assert setup.read["authority"]["source"] == "partner_recorded" and not setup.read["authority"]["client_acknowledged"]
    for model in (Client, Intake, ApplicationProfile, Bucket, BucketFile):
        assert await db.scalar(select(func.count()).select_from(model)) == 0
    before = await db.scalar(select(func.count()).select_from(Event))
    assert (await service.create(db, setup.partner, setup.body))["id"] == setup.id
    assert (await service.list_drafts(db, setup.partner))["total"] == 1
    assert await db.scalar(select(func.count()).select_from(Event)) == before
    signed = AsyncMock(side_effect=AssertionError("No cloud transfer before current authority"))
    monkeypatch.setattr(service.storage, "upload_url", signed)
    record = await db.scalar(select(Consent).where(Consent.draft_id == setup.id))
    record.revoked_at = service.now()
    await db.flush()
    with pytest.raises(HTTPException, match="403"):
        await service.upload_init(db, setup.partner, setup.id, FileUpload(idempotency_key=uuid4(), file_name="Tax.pdf", size_bytes=10))
    signed.assert_not_called()
    assert (await service.read(db, setup.partner, setup.id))["fields"] == {}


@pytest.mark.parametrize("change", [{"tax_consent_reference": None}, {"use_authorized": False}, {"scopes": ["view_financial_documents"]},
    {"expires_at": "2020-01-01T00:00:00Z"}, {"consent_obtained_at": "2030-01-01T00:00:00Z"}])
def test_invalid_or_generic_consent_cannot_start_tax_migration(change):
    with pytest.raises(ValidationError):
        DraftCreate(idempotency_key=uuid4(), client={"full_name": "Client", "email": "client@example.com", "phone": "+14075551212"}, authority=authority(**change))


async def test_exact_firm_member_and_active_standing_scope_drafts_and_sources(db, monkeypatch):
    setup = await setup_draft(db)
    colleague = await person(db, setup.company)
    other_company = await firm(db, "Other " + uuid4().hex)
    outsider = await person(db, other_company, admin=True)
    init, _, _ = await add_source(db, setup, monkeypatch)
    for actor in (colleague, outsider):
        assert (await service.list_drafts(db, actor))["total"] == 0
        with pytest.raises(HTTPException, match="404"):
            await service.read(db, actor, setup.id)
        with pytest.raises(HTTPException, match="404"):
            await service.preview_file(db, actor, setup.id, init["file_id"])
    setup.partner.account_status = "suspended"
    await db.flush()
    with pytest.raises(HTTPException, match="403"):
        await service.read(db, setup.partner, setup.id)


async def test_upload_resume_complete_retry_and_abandon_do_not_create_extra_files(db, monkeypatch):
    setup = await setup_draft(db)
    init, request, read = await add_source(db, setup, monkeypatch)
    assert read["files"][0]["upload_idempotency_key"] == request.idempotency_key
    assert (await service.upload_init(db, setup.partner, setup.id, request))["already_received"]
    assert (await service.complete(db, setup.partner, setup.id, init["file_id"]))["revision"] == read["revision"]
    pending = await service.upload_init(db, setup.partner, setup.id, FileUpload(idempotency_key=uuid4(), file_name="Another.pdf", size_bytes=10))
    abandoned = await service.abandon_upload(db, setup.partner, setup.id, pending["file_id"])
    assert any(item["id"] == pending["file_id"] and item["upload_status"] == "abandoned" for item in abandoned["files"])
    with pytest.raises(HTTPException, match="409"):
        await service.complete(db, setup.partner, setup.id, pending["file_id"])
    assert await db.scalar(select(func.count()).select_from(File)) == 2


async def test_manual_fields_survive_suggestions_and_identity_cannot_change(db, monkeypatch):
    setup = await setup_draft(db)
    await add_source(db, setup, monkeypatch, analysis={"fields": {"business_description": {"value": "Document activity statement", "page": 2, "quote": "Document activity statement"}}, "legal_entity_names": ["Synthetic Client Business"]})
    row = await db.get(Draft, setup.id)
    service.aggregate(row, await service.files(db, row))
    await db.flush()
    assert row.fields["business_description"] == fields()["business_description"]
    updated = await service.patch(db, setup.partner, setup.id, DraftPatch(expected_revision=row.revision, accepted_suggestions=["business_description"]))
    assert updated["fields"]["business_description"] == "Document activity statement"
    assert updated["field_sources"]["business_description"]["page"] == 2
    with pytest.raises(HTTPException, match="409"):
        await service.patch(db, setup.partner, setup.id, DraftPatch(expected_revision=updated["revision"], fields={"email": "other@example.com"}))


async def test_mixed_entity_sources_hold_submission_until_explicit_review(db, monkeypatch):
    setup = await setup_draft(db)
    init, _, _ = await add_source(db, setup, monkeypatch, analysis={"fields": {}, "legal_entity_names": ["Other Client Corporation"]})
    row = await db.get(Draft, setup.id)
    service.aggregate(row, await service.files(db, row))
    await db.flush()
    assert any(item["code"] == "mixed_entities" for item in row.warnings)
    with pytest.raises(HTTPException, match="409"):
        await service.submit(db, setup.partner, setup.id, DraftSubmit(expected_revision=row.revision, idempotency_key=uuid4(), reviewed=True, secure_room_pin="246810"), Request({"type": "http", "headers": []}))
    current = await service.read(db, setup.partner, setup.id)
    resolved = await service.review_sources(db, setup.partner, setup.id, SourceReview(expected_revision=current["revision"],
        reviewed_file_ids=[], excluded_file_ids=[init["file_id"]], same_client_confirmed=True, reason="Confirmed this is another client and excluded the source"))
    assert resolved["review"]["excluded_file_ids"] == [str(init["file_id"])]


def test_zip_limits_paths_nested_files_and_lineage_are_explicit():
    packet = BytesIO()
    with ZipFile(packet, "w") as archive:
        archive.writestr("client/statement.txt", "Actual client statement")
        archive.writestr("../other.txt", "unsafe")
        archive.writestr("nested.zip", "nested")
    entries, skipped = service.storage.archive_entries(packet.getvalue())
    assert entries == [("client/statement.txt", b"Actual client statement")]
    assert {item["reason"] for item in skipped} == {"unsafe_path", "unsupported_or_encrypted"}


def test_zip_forged_directory_count_cannot_bypass_actual_sixty_entry_cap():
    packet = BytesIO()
    with ZipFile(packet, "w") as archive:
        for index in range(61):
            archive.writestr(f"statement-{index}.txt", "Source text")
    raw = bytearray(packet.getvalue())
    end = raw.rfind(b"PK\x05\x06")
    struct.pack_into("<HH", raw, end + 8, 1, 1)
    with pytest.raises(HTTPException, match="422"):
        service.storage.archive_entries(bytes(raw))


def test_zip_renamed_prefixed_nested_archive_is_skipped_without_recursion():
    inner = BytesIO()
    with ZipFile(inner, "w") as archive:
        archive.writestr("other-client.txt", "Private unrelated source")
    outer = BytesIO()
    with ZipFile(outer, "w") as archive:
        archive.writestr("client.txt", "Reviewed client source")
        archive.writestr("nested.txt", b"SFX header\n" + inner.getvalue())
    entries, skipped = service.storage.archive_entries(outer.getvalue())
    assert entries == [("client.txt", b"Reviewed client source")]
    assert skipped == [{"entry": "nested.txt", "reason": "nested_archive"}]


@pytest.mark.parametrize("name,main_part", [("Workbook.xlsx", "xl/workbook.xml"), ("Letter.docx", "word/document.xml")])
def test_transport_detection_preserves_structural_office_files_and_rejects_filename_only_spoof(name, main_part):
    packet = BytesIO()
    with ZipFile(packet, "w") as archive:
        for part in ("[Content_Types].xml", "_rels/.rels", main_part):
            archive.writestr(part, "Office structure")
    assert not service.storage.transport_archive(packet.getvalue(), name, "application/octet-stream")
    assert service.storage.transport_archive(packet.getvalue(), "Packet.zip", "application/zip")
    fake = BytesIO()
    with ZipFile(fake, "w") as archive:
        archive.writestr(main_part, "A filename is not sufficient Office structure")
        archive.writestr("other-client.txt", "Private unrelated source")
    assert service.storage.transport_archive(fake.getvalue(), name, "application/octet-stream")
    assert service.storage.transport_archive(b"SFX header\n" + fake.getvalue(), "Source.txt", "text/plain")


async def test_prepared_packet_submits_real_application_atomically_without_invitation(db, monkeypatch, record_property):
    started = perf_counter()
    setup = await setup_draft(db)
    with pytest.raises(HTTPException, match="422"):
        await service.patch(db, setup.partner, setup.id, DraftPatch(
            expected_revision=setup.read["revision"], fields={"business_ein": "295010382"},
        ))
    updated = await service.patch(db, setup.partner, setup.id, DraftPatch(
        expected_revision=setup.read["revision"], fields={"business_ein": "295010382"},
        business_ein_confirmed=True,
    ))
    assert updated["fields"]["business_ein"] == "29-5010382"
    init, _, _ = await add_source(db, setup, monkeypatch)
    current = await review(db, setup, [init["file_id"]])
    from app.routers import dealer_ai_intake as core
    async def response(_db, intake, **_kwargs):
        return SimpleNamespace(intake=SimpleNamespace(id=intake.id))
    monkeypatch.setattr(core, "_response", response)  # Derived display only; actual validators, ownership and provisioning run.
    monkeypatch.setattr(core.consent_delivery, "deliver_link_checked", AsyncMock(side_effect=AssertionError("No invitations")))
    request = DraftSubmit(expected_revision=current["revision"], idempotency_key=uuid4(), reviewed=True, secure_room_pin="246810")
    result = await service.submit(db, setup.partner, setup.id, request, Request({"type": "http", "headers": []}))
    await db.commit()
    assert result["status"] == "submitted" and not result["submission"]["client_signed"]
    assert result["submission"]["prepared_by_user_id"] == str(setup.partner.id)
    assert await db.scalar(select(func.count()).select_from(Intake)) == 1
    assert await db.scalar(select(func.count()).select_from(ApplicationProfile)) == 1
    ein = await db.scalar(select(ApplicationExtractedFact).where(ApplicationExtractedFact.field_key == "business_ein"))
    assert ein.normalized_value == "29-5010382" and ein.extraction_method == "application_form"
    assert "business_ein" not in result["fields"]
    assert "29-5010382" not in str(result["submission"])
    assert "29-5010382" not in str(await service.list_drafts(db, setup.partner))
    assert "29-5010382" not in str((await db.scalars(select(Event.details))).all())
    file = await db.scalar(select(BucketFile).where(BucketFile.content_hash == hashlib.sha256(b"Synthetic sealed source").hexdigest()))
    assert file.uploaded_by_user_id == setup.partner.id and file.s3_version_id == "storage-version-1"
    replay = await service.submit(db, setup.partner, setup.id, request, Request({"type": "http", "headers": []}))
    assert replay["deduplicated"] and replay["submission"] == result["submission"]
    assert (await service.consent_eligibility(db, company_id=setup.company.id, intake_id=UUID(result["submission"]["intake_id"])))["eligible"] is False
    elapsed = perf_counter() - started
    record_property("prepared_packet_seconds", elapsed)
    assert elapsed < 300


async def test_incomplete_application_does_not_create_shell_client(db):
    setup = await setup_draft(db, complete_fields=False)
    with pytest.raises(HTTPException, match="422"):
        await service.submit(db, setup.partner, setup.id, DraftSubmit(expected_revision=1, idempotency_key=uuid4(), reviewed=True, secure_room_pin="246810"), Request({"type": "http", "headers": []}))
    assert await db.scalar(select(func.count()).select_from(Client)) == 0


async def test_routes_require_current_authority_and_reject_spoofed_client_ack(db):
    setup = await setup_draft(db)
    async with client(db, setup.partner) as api:
        assert (await api.get(f"/partner-workspace/application-drafts/{setup.id}")).status_code == 200
        bad = setup.body.model_dump(mode="json")
        bad["authority"]["source"] = "client_acknowledged"
        assert (await api.post("/partner-workspace/application-drafts", json=bad)).status_code == 422
        assert (await api.post(f"/partner-workspace/application-drafts/{uuid4()}/prefill")).status_code == 404


def partner_prefill_settings(**overrides):
    return Settings(_env_file=None, **{
        "quidity_public_enabled": False, "middesk_prefill_enabled": False,
        "middesk_partner_prefill_enabled": True, "middesk_production_key": "mk_live_test_fixture_for_partner",
        **overrides,
    })


async def test_business_prefill_route_is_opt_in_scoped_and_returns_suggestions_only(db, monkeypatch):
    setup = await setup_draft(db)
    path = f"/partner-workspace/application-drafts/{setup.id}/business-prefill"
    ein_path = f"/partner-workspace/application-drafts/{setup.id}/business-ein"
    updated = await service.patch(db, setup.partner, setup.id, DraftPatch(
        expected_revision=setup.read["revision"], fields={"business_ein": "295010383"}, business_ein_confirmed=True,
    ))
    payload = {"ein": "29-5010382", "expected_revision": updated["revision"], "authorized": True}
    lookup = AsyncMock(return_value=middesk_prefill.PrefillResult(
        status="matched", suggestions=middesk_prefill.BusinessSuggestions(
            legal_name="Synthetic LLC",
            industry=middesk_prefill.IndustrySuggestion(description="Unmapped industry", naics="999998"),
        ),
    ))
    monkeypatch.setattr(middesk_prefill, "lookup", lookup)
    monkeypatch.setattr(middesk_prefill, "allow_partner_lookup", lambda *_: True)
    monkeypatch.setattr(service, "get_settings", lambda: partner_prefill_settings(middesk_partner_prefill_enabled=False))
    async with client(db, setup.partner) as api:
        assert (await api.get(path)).json() == {"enabled": False}
        ein = await api.get(ein_path)
        assert ein.json() == {"ein": "29-5010383"}
        assert ein.headers["cache-control"] == "no-store"
        assert (await api.post(path, json=payload)).json() == {"status": "unavailable", "suggestions": None}
        lookup.assert_not_awaited()
        monkeypatch.setattr(service, "get_settings", partner_prefill_settings)
        capability = await api.get(path)
        assert capability.json() == {"enabled": True}
        assert capability.headers["cache-control"] == "no-store"
        lookup.assert_not_awaited()
        invalid = await api.post(path, json={**payload, "ein": "private invalid identifier"})
        assert invalid.status_code == 422 and "private invalid identifier" not in invalid.text
        for invalid_confirmation in (False, 1):
            assert (await api.post(path, json={**payload, "authorized": invalid_confirmation})).status_code == 422
        assert (await api.post(path, json={**payload, "expected_revision": updated["revision"] + 1})).status_code == 409
        lookup.assert_not_awaited()

        result = await api.post(path, json=payload)
        assert result.status_code == 200 and result.headers["cache-control"] == "no-store"
        assert result.json()["suggestions"]["legal_name"] == "Synthetic LLC"
        assert result.json()["suggestions"]["industry"]["naics"] is None
        assert payload["ein"] not in result.text
    lookup.assert_awaited_once_with("295010382", "mk_live_test_fixture_for_partner")
    assert (await service.read(db, setup.partner, setup.id))["fields"] == updated["fields"]

    other = await firm(db, "Other prefill firm")
    outsider = await person(db, other, admin=True)
    async with client(db, outsider) as api:
        assert (await api.get(path)).status_code == 404
        assert (await api.get(ein_path)).status_code == 404
        assert (await api.post(path, json=payload)).status_code == 404
    assert lookup.await_count == 1
    async with client(db, setup.partner) as api:
        consent = await db.scalar(select(Consent).where(Consent.draft_id == setup.id))
        consent.revoked_at = service.now()
        await db.flush()
        assert (await api.get(ein_path)).status_code == 403


async def test_business_prefill_cache_reuses_matches_within_each_authorized_firm(db, monkeypatch):
    first = await setup_draft(db, complete_fields=False)
    colleague = await setup_draft(db, complete_fields=False, company=first.company)
    another_firm = await setup_draft(db, complete_fields=False)
    settings = partner_prefill_settings()
    monkeypatch.setattr(service, "get_settings", lambda: settings)
    monkeypatch.setattr(middesk_prefill, "allow_partner_lookup", lambda *_: True)
    checked_at = service.now()
    monkeypatch.setattr(middesk_prefill_cache, "_now", lambda: checked_at)
    statuses = [
        middesk_prefill.PrefillResult(status="matched", suggestions=middesk_prefill.BusinessSuggestions(legal_name=name))
        for name in ("First firm match", "Other firm match", "Refreshed firm match")
    ]
    lookup = AsyncMock(side_effect=statuses)
    monkeypatch.setattr(middesk_prefill, "lookup", lookup)
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    cipher = AESGCM(AESGCM.generate_key(bit_length=256))
    monkeypatch.setattr(middesk_prefill_cache.secure_ssns, "_file_cipher", lambda *_args, **_kwargs: cipher)
    monkeypatch.setattr(middesk_prefill_cache, "_secret", lambda: b"fixture-prefill-source-hmac-key")
    public_lookup = AsyncMock(return_value=middesk_prefill.CapturedPrefill(
        middesk_prefill.PrefillResult(
            status="matched", suggestions=middesk_prefill.BusinessSuggestions(legal_name="Public match"),
        ),
        b'{"names":[{"type":"legal","name":"Public match"}]}',
    ))
    monkeypatch.setattr(middesk_prefill, "capture_source", public_lookup)

    async def search(setup, ein="29-5010382"):
        payload = DraftBusinessPrefill(ein=ein, expected_revision=setup.read["revision"], authorized=True)
        result = await service.business_prefill(db, setup.partner, setup.id, payload)
        await db.commit()
        return result

    assert (await search(first)).suggestions.legal_name == "First firm match"
    checked_at += timedelta(days=29, hours=23)
    assert (await search(colleague, "295010382")).suggestions.legal_name == "First firm match"
    lookup.assert_awaited_once()

    record = await db.scalar(select(Consent).where(Consent.draft_id == colleague.id))
    record.revoked_at = service.now()
    await db.commit()
    with pytest.raises(HTTPException, match="403"):
        await search(colleague)
    lookup.assert_awaited_once()

    assert (await search(another_firm)).suggestions.legal_name == "Other firm match"
    async with AsyncSession(db.bind, expire_on_commit=False) as cache_db:
        key = middesk_prefill.partner_configured_key(settings)
        assert key is not None
        result = await middesk_prefill_cache.lookup_cached(cache_db, "295010382", key)
    assert result.suggestions.legal_name == "Public match"

    checked_at += timedelta(hours=1)
    assert (await search(first)).suggestions.legal_name == "Refreshed firm match"
    assert lookup.await_count == 3
    public_lookup.assert_awaited_once()


async def test_business_prefill_discards_result_when_draft_authority_changes(db, monkeypatch):
    setup = await setup_draft(db)
    monkeypatch.setattr(service, "get_settings", partner_prefill_settings)
    monkeypatch.setattr(middesk_prefill, "allow_partner_lookup", lambda *_: True)

    async def revoke_in_flight(*_):
        record = await db.scalar(select(Consent).where(Consent.draft_id == setup.id))
        record.revoked_at = service.now()
        await db.flush()
        return middesk_prefill.PrefillResult(status="matched",
            suggestions=middesk_prefill.BusinessSuggestions(legal_name="Private stale match"))

    monkeypatch.setattr(middesk_prefill, "lookup", revoke_in_flight)
    payload = DraftBusinessPrefill(ein="295010382", expected_revision=setup.read["revision"], authorized=True)
    with pytest.raises(HTTPException, match="403"):
        await service.business_prefill(db, setup.partner, setup.id, payload)


async def test_expired_draft_cannot_upload_and_cleanup_is_bounded_retryable(db, monkeypatch):
    setup = await setup_draft(db)
    await add_source(db, setup, monkeypatch)
    row = await db.get(Draft, setup.id)
    row.expires_at = service.now() - timedelta(days=1)
    for file in await service.files(db, row):
        file.created_at = service.now() - timedelta(days=8)
    await db.commit()
    with pytest.raises(HTTPException, match="409"):
        await service.upload_init(db, setup.partner, setup.id, FileUpload(idempotency_key=uuid4(), file_name="New.pdf", size_bytes=2))
    monkeypatch.setattr(service, "SessionLocal", lambda: AsyncSession(db.bind, expire_on_commit=False))
    discard = AsyncMock(return_value=True)
    monkeypatch.setattr(service.storage, "discard", discard)
    monkeypatch.setattr(service.storage, "discard_sealed_attempts", AsyncMock(return_value=True))
    assert await service.purge_inactive(limit=1) == 1
    await db.refresh(row)
    assert row.purged_at and row.fields == {}
    assert await service.purge_inactive(limit=1) == 0
    assert discard.await_count == 2  # immutable bytes + original browser staging key


async def test_real_second_session_revocation_blocks_held_draft_upload(db, monkeypatch):
    setup = await setup_draft(db)
    held = await db.scalar(select(Consent).where(Consent.draft_id == setup.id))
    async with AsyncSession(db.bind, expire_on_commit=False) as other:
        record = await other.get(Consent, held.id)
        record.revoked_at = service.now()
        await other.commit()
    assert held.revoked_at is None
    with pytest.raises(HTTPException, match="403"):
        await service.upload_init(db, setup.partner, setup.id, FileUpload(idempotency_key=uuid4(), file_name="Source.pdf", size_bytes=4))
    assert held.revoked_at is not None


async def test_background_prefill_suggests_only_and_revoked_work_cannot_persist(db, monkeypatch):
    setup = await setup_draft(db)
    init, _, _ = await add_source(db, setup, monkeypatch)
    await db.commit()
    monkeypatch.setattr(service, "SessionLocal", lambda: AsyncSession(db.bind, expire_on_commit=False))
    from app.services import tax_application_prefill
    extract = AsyncMock(return_value={
        "fields": {"business_description": {"value": "Printed documented activity", "page": 1}},
        "legal_entity_names": ["Synthetic Client Business"], "document_category": "bank_statement",
    })
    monkeypatch.setattr(tax_application_prefill, "extract", extract)
    assert await service.process_one(setup.id)
    row = await db.get(Draft, setup.id, populate_existing=True)
    assert row.fields["business_description"] == fields()["business_description"]
    assert row.suggestions["business_description"]["value"] == "Printed documented activity"
    assert (await db.get(File, init["file_id"], populate_existing=True)).analysis_status == "completed"
    assert (await service.read(db, setup.partner, setup.id))["files"][0]["document_category"] == "bank_statement"
    file = await db.get(File, init["file_id"])
    file.analysis = {"document_category": "unsupported provider data", "source_private": "Never expose"}
    await db.flush()
    projected_file = (await service.read(db, setup.partner, setup.id))["files"][0]
    assert projected_file["document_category"] is None
    assert "source_private" not in projected_file
    file.analysis_status = "pending"
    row.prefill_status = "queued"
    await db.commit()
    async def revoke_during_read(*_args, **_kwargs):
        async with AsyncSession(db.bind, expire_on_commit=False) as other:
            authority_record = await other.scalar(select(Consent).where(Consent.draft_id == setup.id))
            authority_record.revoked_at = service.now()
            await other.commit()
        return {"fields": {"business_description": {"value": "Must not be saved"}}}
    monkeypatch.setattr(tax_application_prefill, "extract", revoke_during_read)
    assert not await service.process_one(setup.id)
    await db.refresh(row)
    assert row.suggestions["business_description"]["value"] == "Printed documented activity"
    assert (await service.read(db, setup.partner, setup.id))["files"] == []


async def test_specific_purpose_recipient_jurisdiction_review_and_revocation_gate_eligibility(db):
    setup = await compensated_file(db, require_collection=False)
    target_firm = await firm(db, "Authorized local referral recipient " + uuid4().hex)
    body = ProfileConsent(profile_id=setup.profile.id, idempotency_key=uuid4(), authority=authority(scopes=[],
        commission_authorized=True, referral_authorized=True, referral_recipient_company_ids=[str(target_firm.id)]))
    record = await service.record_profile_consent(db, setup.owner, body)
    pending = await service.consent_eligibility(db, company_id=setup.company.id, profile_id=setup.profile.id)
    assert pending["status"] == "requires_staff_review" and not pending["eligible"]
    review_body = ConsentReview(expected_version=1, idempotency_key=uuid4(), decision="approved", approved_purposes=["commission", "referral"],
        jurisdictions=["FL"], evidence_refs=["Reviewed signed client tax/referral permission in firm records"], reason="Reviewed this client's specific purposes, recipients and jurisdiction")
    with pytest.raises(HTTPException, match="403"):
        await service.review_consent(db, setup.owner, record["id"], review_body)
    reviewed = await service.review_consent(db, setup.desk, record["id"], review_body)
    assert reviewed["review_revision"] == 1
    assert (await service.review_consent(db, setup.desk, record["id"], review_body)) == reviewed
    assert (await service.consent_eligibility(db, company_id=setup.company.id, intake_id=setup.row.id, lock=True))["eligible"]
    assert (await service.consent_eligibility(db, company_id=setup.company.id, profile_id=setup.profile.id,
        purpose="referral", recipient_company_id=target_firm.id))["eligible"]
    assert not (await service.consent_eligibility(db, company_id=setup.company.id, profile_id=setup.profile.id,
        purpose="referral", recipient_company_id=uuid4()))["eligible"]
    assert not (await service.consent_eligibility(db, company_id=target_firm.id, profile_id=setup.profile.id))["eligible"]
    assert not (await service.consent_eligibility(db, company_id=setup.company.id, profile_id=setup.profile.id, intake_id=uuid4()))["eligible"]
    await service.revoke_consent(db, setup.owner, record["id"], "Client revoked this purpose-specific permission")
    assert not (await service.consent_eligibility(db, company_id=setup.company.id, profile_id=setup.profile.id))["eligible"]


async def test_generic_migration_authority_cannot_be_staff_promoted_to_commission_consent(db):
    setup = await compensated_file(db, require_collection=False)
    record = await service.record_profile_consent(db, setup.owner, ProfileConsent(profile_id=setup.profile.id,
        idempotency_key=uuid4(), authority=authority(scopes=[])))
    with pytest.raises(HTTPException, match="422"):
        await service.review_consent(db, setup.desk, record["id"], ConsentReview(expected_version=1,
            idempotency_key=uuid4(), decision="approved", approved_purposes=["commission"], jurisdictions=["FL"],
            evidence_refs=["Generic migration engagement"], reason="Generic migration evidence does not grant commission disclosure"))


async def test_submission_failure_rolls_back_actual_client_profile_and_file_links(db, monkeypatch):
    setup = await setup_draft(db)
    await db.commit()
    from app.routers import dealer_ai_intake as core
    async def response(_db, intake, **_kwargs):
        return SimpleNamespace(intake=SimpleNamespace(id=intake.id))
    monkeypatch.setattr(core, "_response", response)
    from app.services import partner_client_authority
    monkeypatch.setattr(partner_client_authority, "record_evidence", AsyncMock(side_effect=RuntimeError("Synthetic transaction failure")))
    body = DraftSubmit(expected_revision=setup.read["revision"], idempotency_key=uuid4(), reviewed=True, secure_room_pin="246810")
    with pytest.raises(RuntimeError):
        async with db.begin_nested():
            await service.submit(db, setup.partner, setup.id, body, Request({"type": "http", "headers": []}))
    for model in (Client, Intake, ApplicationProfile, Bucket, BucketFile):
        assert await db.scalar(select(func.count()).select_from(model)) == 0
    row = await db.get(Draft, setup.id, populate_existing=True)
    assert row.status == "draft" and row.submission is None


async def test_opaque_non_tax_declaration_never_sends_pdf_bytes_to_external_ai(db, monkeypatch):
    from app.services import bucket_ai, tax_application_prefill
    setup = await setup_draft(db)
    init, _, _ = await add_source(db, setup, monkeypatch)
    file = await db.get(File, init["file_id"])
    def attach(**kwargs):
        kwargs["content"].append({"type": "document", "source": {"type": "base64", "data": "opaque tax scan"}})
        return True, 1, 0
    monkeypatch.setattr(bucket_ai, "_append_review_file_content", attach)
    from app.services.ai import bedrock_client
    external = AsyncMock(side_effect=AssertionError("Opaque PDF must not reach external AI"))
    monkeypatch.setattr(bedrock_client, "get_client", external)
    result = await tax_application_prefill.extract(db, file, tax_authorized=False)
    assert result["manual_review"] and result["fields"] == {}
    external.assert_not_called()


async def test_tax_return_category_cannot_bypass_tax_document_authority(db, monkeypatch):
    from app.services import bucket_ai, tax_application_prefill
    from app.services.ai import bedrock_client, usage

    setup = await setup_draft(db)
    init, _, _ = await add_source(db, setup, monkeypatch)
    file = await db.get(File, init["file_id"])

    def attach(**kwargs):
        kwargs["content"].append({"type": "text", "text": "Synthetic source"})
        return True, 0, 0

    monkeypatch.setattr(bucket_ai, "_append_review_file_content", attach)
    monkeypatch.setattr(tax_application_prefill, "get_settings", lambda: SimpleNamespace(bedrock_enabled=True))
    monkeypatch.setattr(bedrock_client, "get_client", lambda: None)
    monkeypatch.setattr(bedrock_client, "model_light", lambda: "synthetic-model")
    reply = SimpleNamespace(content=[SimpleNamespace(
        text='{"document_category":"personal_tax_return","tax_document":false,"fields":{}}',
    )])
    monkeypatch.setattr(usage, "tracked_messages_create", AsyncMock(return_value=reply))
    denied = await tax_application_prefill.extract(db, file, tax_authorized=False)
    assert denied["authority_blocked"] and tax_application_prefill.document_category(denied) is None
    allowed = await tax_application_prefill.extract(db, file, tax_authorized=True)
    assert allowed["tax_document"] is True and allowed["document_category"] == "personal_tax_return"


async def test_non_tax_promotion_requires_exact_explicit_review_and_cannot_override_detected_tax(db, monkeypatch):
    setup = await setup_draft(db)
    consent = await db.scalar(select(Consent).where(Consent.draft_id == setup.id))
    consent.snapshot = {**consent.snapshot, "tax_information_included": False, "tax_consent_reference": None}
    await db.flush()
    init, _, read = await add_source(db, setup, monkeypatch)
    body = SourceReview(expected_revision=read["revision"], reviewed_file_ids=[init["file_id"]], same_client_confirmed=True,
        reason="Actually reviewed the contents of this source for this client")
    with pytest.raises(HTTPException, match="422"):
        await service.review_sources(db, setup.partner, setup.id, body)
    reviewed = await service.review_sources(db, setup.partner, setup.id, body.model_copy(update={"non_tax_confirmed": True}))
    assert reviewed["review"]["non_tax_confirmed"] and reviewed["review"]["reviewed_by_user_id"] == str(setup.partner.id)
    file = await db.get(File, init["file_id"])
    file.analysis = {"tax_document": True}
    await db.flush()
    with pytest.raises(HTTPException, match="403"):
        await service.review_sources(db, setup.partner, setup.id, body.model_copy(update={"expected_revision": reviewed["revision"], "non_tax_confirmed": True}))


async def test_only_reviewed_zip_children_promote_never_transport_or_excluded_client(db, monkeypatch):
    setup = await setup_draft(db)
    packet = BytesIO()
    with ZipFile(packet, "w") as archive:
        archive.writestr("right/client.txt", "This client's supported source")
        archive.writestr("other/client.txt", "Another client's private source")
    raw = b"Prefixed self-extracting transport header\n" + packet.getvalue()
    objects = {"immutable/archive": raw}
    monkeypatch.setattr(service.storage, "upload_url", lambda *_: ("https://upload.example.test/zip", {}))
    async def seal(_file):
        return "immutable/archive", "v1", hashlib.sha256(raw).hexdigest(), raw
    async def put_child(_draft, name, data, _type):
        key = "immutable/" + name
        objects[key] = data
        return key, "child-v1"
    async def read_file(file):
        return objects[file.s3_key]
    monkeypatch.setattr(service.storage, "seal", seal)
    monkeypatch.setattr(service.storage, "put_child", put_child)
    monkeypatch.setattr(service.storage, "read", read_file)
    # An archive renamed as a PDF must still be expanded and never promoted
    # wholesale with excluded client entries inside it.
    uploaded = await service.upload_init(db, setup.partner, setup.id, FileUpload(idempotency_key=uuid4(), file_name="Clients.pdf", content_type="application/pdf", size_bytes=len(raw)))
    current = await service.complete(db, setup.partner, setup.id, uploaded["file_id"])
    good = next(item for item in current["files"] if item["entry_path"] == "right/client.txt")
    other = next(item for item in current["files"] if item["entry_path"] == "other/client.txt")
    reviewed = await service.review_sources(db, setup.partner, setup.id, SourceReview(expected_revision=current["revision"],
        reviewed_file_ids=[good["id"]], excluded_file_ids=[other["id"]], same_client_confirmed=True,
        reason="Reviewed both entries and excluded the unrelated client's source"))
    from app.routers import dealer_ai_intake as core
    async def response(_db, intake, **_kwargs):
        return SimpleNamespace(intake=SimpleNamespace(id=intake.id))
    monkeypatch.setattr(core, "_response", response)
    result = await service.submit(db, setup.partner, setup.id, DraftSubmit(expected_revision=reviewed["revision"], idempotency_key=uuid4(),
        reviewed=True, secure_room_pin="246810"), Request({"type": "http", "headers": []}))
    assert result["submission"]["document_count"] == 1
    targets = list((await db.scalars(select(BucketFile))).all())
    assert len(targets) == 1 and targets[0].s3_key == "immutable/right/client.txt"
    assert targets[0].zip_entry_path == "right/client.txt" and str(uploaded["file_id"]) in targets[0].source_detail


async def test_public_campaign_is_whitelisted_persisted_and_available_to_staff_read(db):
    from app.models.professional_partner_application import ProfessionalPartnerApplication
    from app.routers.foreclosure_rescue import (
        ProfessionalPartnerApplicationRead,
        professional_public_router,
    )
    app = FastAPI()
    app.include_router(professional_public_router)
    app.dependency_overrides[get_db] = lambda: db
    payload = {"company_name": "Synthetic CPA practice", "firm_type": "cpa_firm", "specialties": ["Business tax"],
        "geographic_states": ["FL"], "contact_name": "Synthetic CPA", "contact_email": "synthetic-cpa@example.com",
        "contact_phone": "+14075551212", "consent": True, "campaign_key": "tax-season-2027"}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as api:
        assert (await api.post("/public/partner-applications", json={**payload, "campaign_key": "invented-campaign"})).status_code == 422
        response = await api.post("/public/partner-applications", json=payload)
    assert response.status_code == 201
    row = await db.get(ProfessionalPartnerApplication, UUID(response.json()["id"]))
    assert row.campaign_key == "tax-season-2027"
    assert ProfessionalPartnerApplicationRead.model_validate(row).campaign_key == row.campaign_key


def test_staged_cleanup_deletes_pinned_versions_not_just_a_delete_marker(monkeypatch):
    from app.services import tax_application_storage as storage
    key = "partner-staging/firm/draft/upload"
    remaining = [{"Key": key, "VersionId": "sealed-version"}, {"Key": key, "VersionId": "replayed-version"}]
    deleted = []
    class S3:
        def list_object_versions(self, **_kwargs):
            return {"Versions": list(remaining), "DeleteMarkers": []}
        def delete_objects(self, **kwargs):
            for item in kwargs["Delete"]["Objects"]:
                deleted.append(item)
            remaining.clear()
            return {}
        def delete_object(self, **_kwargs):
            raise AssertionError("A delete marker alone cannot remove retained sensitive versions")
    monkeypatch.setattr(storage.upload_validation, "_s3_client", lambda: S3())
    assert storage._discard_versions(key)
    assert {item["VersionId"] for item in deleted} == {"sealed-version", "replayed-version"}
    assert all(item["Key"] == key for item in deleted)


async def test_revocation_during_held_source_read_prevents_external_ai_call(db, monkeypatch):
    setup = await setup_draft(db)
    await add_source(db, setup, monkeypatch)
    await db.commit()
    monkeypatch.setattr(service, "SessionLocal", lambda: AsyncSession(db.bind, expire_on_commit=False))
    from app.services import bucket_ai, tax_application_prefill
    from app.services.ai import bedrock_client
    async def held_read(_file):
        async with AsyncSession(db.bind, expire_on_commit=False) as other:
            record = await other.scalar(select(Consent).where(Consent.draft_id == setup.id))
            record.revoked_at = service.now()
            await other.commit()
        return b"Prepared source after revocation"
    def attach(**kwargs):
        kwargs["content"].append({"type": "text", "text": "Locally prepared financial document"})
        return True, 0, 0
    monkeypatch.setattr(service.storage, "read", held_read)
    monkeypatch.setattr(bucket_ai, "_append_review_file_content", attach)
    monkeypatch.setattr(tax_application_prefill, "get_settings", lambda: SimpleNamespace(bedrock_enabled=True))
    external = AsyncMock(side_effect=AssertionError("Revoked bytes must not reach external AI"))
    monkeypatch.setattr(bedrock_client, "get_client", external)
    assert not await service.process_one(setup.id)
    external.assert_not_called()


def test_staging_seal_stays_within_exact_tenant_draft_prefix(monkeypatch):
    from app.services import tax_application_storage as storage
    copied = []
    class S3:
        def copy_object(self, **kwargs):
            copied.append(kwargs)
            return {"VersionId": "sealed-exact-version"}
    monkeypatch.setattr(storage.upload_validation, "_s3_client", lambda: S3())
    monkeypatch.setattr(storage, "get_settings", lambda: SimpleNamespace(s3_bucket="synthetic-bucket", buckets_kms_key_id="synthetic-kms"))
    key, version = storage._seal_staging("partner-staging/exact-firm/exact-draft/uploads/browser-key", uuid4())
    assert key.startswith("partner-staging/exact-firm/exact-draft/sealed/") and version == "sealed-exact-version"
    assert copied[0]["SSEKMSKeyId"] == "synthetic-kms" and copied[0]["CopySource"]["Key"].endswith("uploads/browser-key")
    with pytest.raises(ValueError):
        storage._seal_staging("buckets/other-client/source", uuid4())


async def test_qc_origin_referral_permission_is_named_staff_only_and_never_creates_ownership_or_commission(db):
    desk = await person(db, role=Role.SUPER_ADMIN)
    target = await firm(db, "Named receiving CPA firm " + uuid4().hex)
    recipient = await person(db, target, admin=True)
    bucket = Bucket(name="QC-origin client")
    db.add(bucket)
    await db.flush()
    intake = Intake(bucket_id=bucket.id, full_name="QC Client", email="qc-client@example.com", token_hash=uuid4().hex)
    db.add(intake)
    await db.flush()
    profile = ApplicationProfile(intake_id=intake.id, primary_bucket_id=bucket.id)
    db.add(profile)
    await db.flush()
    body = ProfileConsent(profile_id=profile.id, idempotency_key=uuid4(), recipient_company_id=target.id,
        authority=authority(scopes=[], referral_authorized=True, referral_recipient_company_ids=[str(target.id)]))
    with pytest.raises(HTTPException):
        await service.record_profile_consent(db, recipient, body)
    record = await service.record_profile_consent(db, desk, body)
    assert (await service.profile_consents(db, desk, profile.id))["qc_origin_referral"]
    await service.review_consent(db, desk, record["id"], ConsentReview(expected_version=1, idempotency_key=uuid4(),
        decision="approved", approved_purposes=["referral"], jurisdictions=["FL"], evidence_refs=["Exact named-recipient client disclosure"],
        reason="Reviewed the client's permission for this exact local CPA introduction"))
    assert (await service.consent_eligibility(db, company_id=target.id, profile_id=profile.id, purpose="referral", recipient_company_id=target.id))["eligible"]
    assert not (await service.consent_eligibility(db, company_id=target.id, profile_id=profile.id, purpose="commission"))["eligible"]
    assert intake.broker_id is None and intake.referral_partner_company_id is None
    assert not await db.get(service.partners.PartnerFileLink, intake.id)
    with pytest.raises(HTTPException, match="403"):
        await service.record_profile_consent(db, desk, body.model_copy(update={"idempotency_key": uuid4(),
            "authority": body.authority.model_copy(update={"commission_authorized": True})}))


async def test_rejected_seal_uses_exact_version_cleanup_and_keeps_attempt_prefix_recoverable(monkeypatch):
    from app.services import tax_application_storage as storage
    from app.services import upload_validation
    file_id = uuid4()
    sealed = f"partner-staging/firm/draft/sealed/{file_id}/failed-attempt"
    monkeypatch.setattr(storage, "_seal_staging", lambda *_: (sealed, "sensitive-version"))
    monkeypatch.setattr(storage.upload_validation, "validate_s3_pdf_upload", AsyncMock(side_effect=upload_validation.PasswordProtectedPDF("Locked")))
    cleanup = AsyncMock(return_value=False)
    monkeypatch.setattr(storage, "discard", cleanup)
    file = SimpleNamespace(id=file_id, s3_key="partner-staging/firm/draft/uploads/original", file_name="Tax.pdf", content_type="application/pdf", size_bytes=10)
    with pytest.raises(HTTPException, match="422"):
        await storage.seal(file)
    cleanup.assert_awaited_once_with(sealed)
    # No false received/deleted state: original upload metadata remains usable
    # for a retry and its exact file-ID prefix locates failed immutable copies.
    assert file.s3_key.endswith("uploads/original") and str(file.id) in sealed


async def test_promoted_sources_cannot_reuse_cached_ai_after_processing_consent_revoked(db, monkeypatch):
    setup = await setup_draft(db)
    init, _, _ = await add_source(db, setup, monkeypatch)
    current = await review(db, setup, [init["file_id"]])
    from app.routers import dealer_ai_intake as core
    async def response(_db, intake, **_kwargs):
        return SimpleNamespace(intake=SimpleNamespace(id=intake.id))
    monkeypatch.setattr(core, "_response", response)
    result = await service.submit(db, setup.partner, setup.id, DraftSubmit(expected_revision=current["revision"], idempotency_key=uuid4(),
        reviewed=True, secure_room_pin="246810"), Request({"type": "http", "headers": []}))
    target = await db.scalar(select(BucketFile))
    assert await service.staged_promoted_source_authorized(db, target)
    # A later commission-only permission is not processing authority and does
    # not silently supersede the still-valid specific migration permission.
    profile_id = UUID(result["submission"]["profile_id"])
    await service.record_profile_consent(db, setup.partner, ProfileConsent(profile_id=profile_id, idempotency_key=uuid4(),
        authority=authority(scopes=[], commission_authorized=True)))
    assert await service.staged_promoted_source_authorized(db, target)
    original = await db.scalar(select(Consent).where(Consent.draft_id == setup.id))
    original.revoked_at = service.now()
    await db.flush()
    from app.services import bucket_ai
    cached = AsyncMock(side_effect=AssertionError("No cached summary after consent revocation"))
    monkeypatch.setattr(bucket_ai, "_cached_file_analysis", cached)
    monkeypatch.setattr(bucket_ai, "_fetch_file", lambda *_: (_ for _ in ()).throw(AssertionError("No source fetch after revocation")))
    assert await bucket_ai.analyze_bucket_file(db, target) is None
    cached.assert_not_awaited()
    bucket = await db.get(Bucket, target.bucket_id)
    await db.refresh(bucket, attribute_names=["files"])
    context = AsyncMock(side_effect=AssertionError("No cached financial chat context after processing consent revocation"))
    monkeypatch.setattr(bucket_ai, "_chat_context", context)
    with pytest.raises(HTTPException, match="403"):
        await bucket_ai.create_chat_reply(db, bucket=bucket, audience="admin", message="Summarize current financials",
            actor_name=setup.partner.name, user=setup.partner)
    context.assert_not_awaited()


async def test_promoted_guard_rejects_changed_sealed_hash_and_changed_canonical_client(db, monkeypatch):
    setup = await setup_draft(db)
    init, _, _ = await add_source(db, setup, monkeypatch)
    current = await review(db, setup, [init["file_id"]])
    from app.routers import dealer_ai_intake as core
    async def response(_db, intake, **_kwargs):
        return SimpleNamespace(intake=SimpleNamespace(id=intake.id))
    monkeypatch.setattr(core, "_response", response)
    result = await service.submit(db, setup.partner, setup.id, DraftSubmit(expected_revision=current["revision"], idempotency_key=uuid4(),
        reviewed=True, secure_room_pin="246810"), Request({"type": "http", "headers": []}))
    target = await db.scalar(select(BucketFile))
    assert not await service.staged_promoted_source_authorized(db, target, raw=b"Changed sealed bytes")
    profile = await db.get(ApplicationProfile, UUID(result["submission"]["profile_id"]))
    replacement = Client(name="Different client", email="different-client@example.com")
    db.add(replacement)
    await db.flush()
    profile.client_id = replacement.id
    await db.flush()
    assert not await service.staged_promoted_source_authorized(db, target)
