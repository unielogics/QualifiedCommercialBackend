"""Real source dates, global picker ordering, and exact-binary previews."""
from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import UUID, uuid4

import pytest
from fastapi import FastAPI, HTTPException
from httpx import ASGITransport, AsyncClient

from app.capital_partners import router_loans
from app.capital_partners.services import loans
from app.db import get_db
from app.deps import get_current_user
from app.enums import DocStatus, Role
from app.models.bucket import BucketFile
from app.models.client import Client
from app.models.document import Document
from app.models.document_file_version import DocumentFileVersion
from app.models.loan import Loan
from app.models.servicing_contract import ServicingContract
from app.routers import application_communications as communications
from app.routers import application_profiles as profile_routes
from app.routers import buckets
from app.routers import documents as document_routes
from app.routers import servicing_portfolio as servicing_routes
from app.services import financial_workspace as workspace
from app.services import investor_collateral, servicing_documents
from app.tests import test_debt_balance_edit as fixtures
from app.tests.test_financial_metric_review import build, pnl
from app.tests.test_servicing_portfolio import facility

template_database = fixtures.template_database
db = fixtures.db
env = fixtures.env
STAMP = datetime(2026, 11, 1, 12, tzinfo=UTC)


async def upload(db, env, index, **values):
    file = BucketFile(id=UUID(int=100 + index), bucket_id=env.bucket.id,
        file_name=f"Note {index}.pdf", s3_key=f"test/{index}", content_type="application/pdf",
        size_bytes=100, status="uploaded", created_at=STAMP + timedelta(days=index), **values)
    db.add(file)
    await db.flush()
    return file


@pytest.mark.parametrize("kind", ["contract", "investor"])
async def test_global_date_order_and_filename_search_happen_before_pagination(db, env, kind):
    loan = facility(env.profile.id)
    db.add(loan)
    old = await upload(db, env, 1)
    middle = await upload(db, env, 2)
    newest = await upload(db, env, 3)
    old.file_name, middle.file_name, newest.file_name = "Z note.pdf", "M note.pdf", "A note.pdf"
    deleted = await upload(db, env, 4, deleted_at=STAMP)
    uploading = await upload(db, env, 5)
    uploading.status = "uploading"
    foreign = await upload(db, env, 6)
    foreign.bucket_id = uuid4()
    await db.flush()
    async def page(sort, offset=0, q="note"):
        return await (servicing_documents.contract_files(db, loan, env.profile, q, offset, 1, sort)
            if kind == "contract" else loans.candidates(db, loan, env.profile, q, offset, 1, sort))
    assert (await page("newest"))["items"][0]["id"] == newest.id
    assert (await page("oldest"))["items"][0]["id"] == old.id
    second = await page("oldest", 1)
    assert second["has_more"] and second["items"][0]["id"] == middle.id
    assert second["items"][0]["created_at"].replace(tzinfo=UTC) == middle.created_at.replace(tzinfo=UTC)
    assert second["items"][0]["preview_path"].endswith(f"/files/{middle.id}/url")
    assert (await page("newest", q="Z NOTE"))["items"][0]["id"] == old.id
    assert not (await page("newest", q="%"))["items"]
    assert deleted.id not in [(await page("oldest", offset))["items"][0]["id"] for offset in range(3)]
    if kind == "contract":
        db.add(ServicingContract(facility_id=loan.id, source_file_id=middle.id, title="Retained",
            executed_on=date(2026, 12, 1), sha256="a" * 64, document_bytes=b"%PDF-test"))
        await db.flush()
        assert (await page("oldest", 1))["items"][0]["id"] == newest.id


async def test_candidate_routes_validate_and_forward_global_date_order(db, env):
    loan = facility(env.profile.id)
    db.add(loan)
    old, newest = await upload(db, env, 1), await upload(db, env, 2)
    app = FastAPI()
    app.include_router(servicing_routes.router)
    app.include_router(router_loans.admin_router)
    app.dependency_overrides[get_current_user] = lambda: env.actor
    async def session():
        yield db
    app.dependency_overrides[get_db] = session
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        for path in (f"/servicing/loans/{loan.id}/contract-files", f"/capital/admin/loans/{loan.id}/document-candidates"):
            assert (await client.get(path, params={"sort": "oldest", "limit": 1})).json()["items"][0]["id"] == str(old.id)
            assert (await client.get(path, params={"sort": "newest", "limit": 1})).json()["items"][0]["id"] == str(newest.id)
            assert (await client.get(path, params={"sort": "invalid"})).status_code == 422


async def test_picker_projections_keep_actual_file_creation_not_plan_or_quote_dates(db, env, monkeypatch):
    file = await upload(db, env, 1)
    snapshot = await workspace.load_workspace(db, env.profile, kind="debt_schedule", actor=env.actor)
    assert next(row for row in snapshot["evidence"] if row["file_id"] == str(file.id))["created_at"] == file.created_at.isoformat()
    collateral = await investor_collateral.read(db, env.profile, env.actor)
    assert next(row for row in collateral.source_file_options if row["id"] == str(file.id))["created_at"] == file.created_at.isoformat()
    monkeypatch.setattr(communications, "_direct_client_contact_suppressed", AsyncMock(return_value=False))
    monkeypatch.setattr(communications.file_contacts, "load_sources", AsyncMock(return_value=SimpleNamespace(profile=env.profile)))
    monkeypatch.setattr(communications.file_contacts, "business_label", lambda _: "Example")
    monkeypatch.setattr(communications.merchant_offers, "current_offer", AsyncMock(return_value=None))
    monkeypatch.setattr(communications.production_term_sheets, "current_sheet", AsyncMock(return_value=None))
    monkeypatch.setattr(communications.application_terms, "current_term_sheet", AsyncMock(return_value=None))
    monkeypatch.setattr(communications.profiles, "evidence_state", AsyncMock(return_value=SimpleNamespace(files=[SimpleNamespace(id=file.id)])))
    monkeypatch.setattr(communications, "_raw_merchant_offer_file_ids", AsyncMock(return_value=set()))
    option = (await communications._email_attachment_options(db, env.profile)).options[0]
    assert option.created_at == file.created_at
    assert option.preview_path == f"/application-profiles/{env.profile.id}/evidence/files/{file.id}/url"


def test_noi_picker_uses_document_clock_and_keeps_legacy_unknown():
    row = pnl()
    row["document_created_at"] = STAMP.isoformat()
    assert build([row])["noi"]["review"]["sources"][0]["created_at"] == STAMP.isoformat()
    row.pop("document_created_at")
    assert build([row])["noi"]["review"]["sources"][0]["created_at"] is None


async def test_exact_evidence_url_includes_preview_metadata_without_workspace_load(db, env, monkeypatch):
    file = await upload(db, env, 1)
    file.content_hash, file.s3_version_id = "a" * 64, "storage-version"
    monkeypatch.setattr(profile_routes.profiles, "load_profile", AsyncMock(return_value=env.profile))
    inventory = AsyncMock(side_effect=AssertionError("Primary preview must not load all evidence"))
    monkeypatch.setattr(profile_routes.profiles, "evidence_state", inventory)
    monkeypatch.setattr(profile_routes.profiles, "log_profile_action", AsyncMock())
    signer = Mock(return_value="https://example.test/preview")
    monkeypatch.setattr(buckets, "_download_url", signer)
    monkeypatch.setattr(buckets, "_sheet_preview_payload", lambda _: None)
    workspace_read = AsyncMock(side_effect=AssertionError("Preview must not load the workspace"))
    monkeypatch.setattr(workspace, "load_workspace", workspace_read)
    result = await profile_routes.get_application_evidence_file_url(env.profile.id, file.id, env.actor, db,
        expected_content_hash="a" * 64)
    assert result["url"] == "https://example.test/preview" and result["expires_in"] == 900
    assert result["file"] == {"id": file.id, "file_name": file.file_name, "content_type": "application/pdf",
        "size_bytes": 100, "created_at": file.created_at, "content_hash": "a" * 64}
    assert signer.call_args.kwargs["version_id"] == "storage-version"
    workspace_read.assert_not_awaited()
    inventory.assert_not_awaited()
    with pytest.raises(HTTPException) as error:
        await profile_routes.get_application_evidence_file_url(env.profile.id, file.id, env.actor, db,
            expected_content_hash="b" * 64)
    assert error.value.status_code == 409 and signer.call_count == 1


@pytest.mark.parametrize("state", ["deleted", "rejected", "internal", "external", "linked"])
async def test_preview_fast_path_keeps_binary_visibility_and_external_selection_checks(db, env, monkeypatch, state):
    file = await upload(db, env, 1)
    if state == "deleted":
        file.deleted_at = STAMP
    elif state == "rejected":
        file.status = "rejected"
    elif state == "internal":
        file.source_kind, file.source_detail = "generated", "package_readiness:coverage_plan:v1"
    elif state in {"external", "linked"}:
        file.bucket_id = uuid4()
    monkeypatch.setattr(profile_routes.profiles, "load_profile", AsyncMock(return_value=env.profile))
    inventory = AsyncMock(return_value=SimpleNamespace(files=[SimpleNamespace(id=file.id)] if state == "linked" else []))
    monkeypatch.setattr(profile_routes.profiles, "evidence_state", inventory)
    monkeypatch.setattr(profile_routes.profiles, "log_profile_action", AsyncMock())
    signer = Mock(return_value="https://example.test/selected")
    monkeypatch.setattr(buckets, "_download_url", signer)
    monkeypatch.setattr(buckets, "_sheet_preview_payload", lambda _: None)
    if state == "linked":
        assert (await profile_routes.get_application_evidence_file_url(env.profile.id, file.id, env.actor, db))["url"]
        inventory.assert_awaited_once()
        signer.assert_called_once()
    else:
        with pytest.raises(HTTPException) as error:
            await profile_routes.get_application_evidence_file_url(env.profile.id, file.id, env.actor, db)
        assert error.value.status_code == 404
        signer.assert_not_called()
        assert inventory.await_count == int(state in {"internal", "external"})


@pytest.mark.parametrize("analysis_status", ["completed", "rejected"])
async def test_preview_of_owned_review_evidence_does_not_accept_it_or_load_all_analysis(db, env, monkeypatch, analysis_status):
    from app.models.bucket import BucketFileAnalysis

    file = await upload(db, env, 1)
    analysis = BucketFileAnalysis(bucket_file_id=file.id, bucket_id=env.bucket.id, content_hash="a" * 64,
        analysis_version=1, provider="test", status=analysis_status, classification="tax_return",
        analysis={"key_facts": {"entity_name": "A different business", "tax_year": "2025"}})
    db.add(analysis)
    await db.flush()
    # The previous inventory policy permits inspection, independently of its
    # financial identity/rejection review; the fast path must keep that policy.
    before = await profile_routes.profiles.evidence_state(db, env.profile)
    item = next(item for item in before.files if item.id == file.id)
    assert item.analysis_status == analysis_status
    if analysis_status == "completed":
        assert item.identity_association["status"] == "conflict"
    original = dict(analysis.analysis)
    monkeypatch.setattr(profile_routes.profiles, "load_profile", AsyncMock(return_value=env.profile))
    inventory = AsyncMock(side_effect=AssertionError("Owned preview must not query all file analyses"))
    monkeypatch.setattr(profile_routes.profiles, "evidence_state", inventory)
    monkeypatch.setattr(profile_routes.profiles, "log_profile_action", AsyncMock())
    monkeypatch.setattr(buckets, "_download_url", lambda *_, **__: "https://example.test/review")
    monkeypatch.setattr(buckets, "_sheet_preview_payload", lambda _: None)
    assert (await profile_routes.get_application_evidence_file_url(env.profile.id, file.id, env.actor, db))["url"]
    inventory.assert_not_awaited()
    assert analysis.status == analysis_status and analysis.analysis == original


async def legacy_documents(db):
    client = Client(id=uuid4(), name="Example client")
    loan = Loan(id=uuid4(), client_id=client.id, deal_id="PICKER-1", address="Example", type="bridge", amount=1000)
    rows = [Document(id=uuid4(), loan_id=loan.id, name=f"Request label {i}", s3_key=f"stored/{i}",
        status=DocStatus.RECEIVED, requested_on=date(2020, 1, 1), received_on=date(2021, 1, 1),
        ai_scan_status="scanned") for i in range(4)]
    db.add_all([client, loan, *rows])
    await db.flush()
    current = DocumentFileVersion(id=uuid4(), document_id=rows[0].id, version_number=1,
        file_name="Actual uploaded name.pdf", content_type="application/pdf", s3_key=rows[0].s3_key,
        s3_version_id="exact-storage-version", status="uploaded", source="upload", uploaded_at=STAMP)
    historical = DocumentFileVersion(id=uuid4(), document_id=rows[1].id, version_number=1,
        file_name="Legacy request label", content_type="application/octet-stream", s3_key=rows[1].s3_key,
        status="uploaded", source="legacy_baseline", created_at=STAMP)
    mismatch = DocumentFileVersion(id=uuid4(), document_id=rows[3].id, version_number=2,
        file_name="Wrong pointer.pdf", content_type="application/pdf", s3_key=rows[3].s3_key,
        status="uploaded", source="upload", uploaded_at=STAMP)
    db.add_all([current, historical, mismatch])
    rows[0].current_file_version_id = current.id
    rows[1].current_file_version_id = historical.id
    rows[3].current_file_version_id = current.id  # exact identity is required, not just a live version ID
    await db.flush()
    return client, loan, rows, current


async def test_legacy_document_metadata_is_batched_and_exact_current_version_only(db, monkeypatch):
    _, _, rows, current = await legacy_documents(db)
    query = AsyncMock(wraps=db.execute)
    monkeypatch.setattr(db, "execute", query)
    reads = await document_routes._document_reads(db, rows)
    query.assert_awaited_once()
    assert reads[0].file_name == current.file_name and reads[0].uploaded_at == STAMP
    assert reads[0].preview_path == f"/documents/{rows[0].id}/preview"
    for item in reads[1:]:
        assert item.file_name is None and item.uploaded_at is None
    assert reads[1].preview_path and reads[2].preview_path
    assert reads[3].preview_path is None


async def test_document_preview_requires_loan_scope_and_pins_current_storage_version(db, monkeypatch):
    client, _, rows, current = await legacy_documents(db)
    signer = Mock(return_value="https://example.test/exact")
    monkeypatch.setattr(document_routes.upload_validation, "_s3_client", lambda: SimpleNamespace(generate_presigned_url=signer))
    monkeypatch.setattr(document_routes, "get_settings", lambda: SimpleNamespace(s3_bucket="test"))
    allowed = SimpleNamespace(role=Role.CLIENT, client=client)
    result = await document_routes.document_preview(rows[0].id, allowed, db)
    assert result["url"] == "https://example.test/exact" and result["expires_in"] == 900
    assert result["file"] == {"id": rows[0].id, "file_name": current.file_name, "content_type": current.content_type,
        "uploaded_at": current.uploaded_at, "content_hash": current.content_hash, "document_version_number": 1}
    params = signer.call_args.kwargs["Params"]
    assert params["Key"] == current.s3_key and params["VersionId"] == "exact-storage-version"
    assert params["ResponseContentDisposition"].startswith("inline;")
    for user, row in [(SimpleNamespace(role=Role.CLIENT, client=SimpleNamespace(id=uuid4())), rows[0]),
                      (SimpleNamespace(role=Role.CAPITAL_PARTNER), rows[0]), (allowed, rows[3])]:
        with pytest.raises(HTTPException) as error:
            await document_routes.document_preview(row.id, user, db)
        assert error.value.status_code == 404
    assert signer.call_count == 1


async def test_document_preview_reports_replacement_metadata_from_the_same_current_binary(db, monkeypatch):
    client, _, rows, old_version = await legacy_documents(db)
    listed = (await document_routes._document_reads(db, rows[:1]))[0]
    assert listed.file_name == "Actual uploaded name.pdf"
    replacement = DocumentFileVersion(id=uuid4(), document_id=rows[0].id, version_number=2,
        file_name="Replacement filename.png", content_type="image/png", s3_key="replacement/current",
        s3_version_id="storage-replacement", content_hash="b" * 64, status="uploaded", source="upload",
        uploaded_at=STAMP + timedelta(days=3))
    db.add(replacement)
    rows[0].current_file_version_id, rows[0].s3_key = replacement.id, replacement.s3_key
    await db.flush()
    signer = Mock(return_value="https://example.test/replacement")
    monkeypatch.setattr(document_routes.upload_validation, "_s3_client", lambda: SimpleNamespace(generate_presigned_url=signer))
    monkeypatch.setattr(document_routes, "get_settings", lambda: SimpleNamespace(s3_bucket="test"))
    result = await document_routes.document_preview(rows[0].id, SimpleNamespace(role=Role.CLIENT, client=client), db)
    assert result["file"] == {"id": rows[0].id, "file_name": "Replacement filename.png", "content_type": "image/png",
        "uploaded_at": replacement.uploaded_at, "content_hash": "b" * 64, "document_version_number": 2}
    params = signer.call_args.kwargs["Params"]
    assert params["Key"] == replacement.s3_key and params["VersionId"] == "storage-replacement"
    assert params["ResponseContentType"] == "image/png"
    assert "Replacement%20filename.png" in params["ResponseContentDisposition"]
    assert old_version.file_name == "Actual uploaded name.pdf"
