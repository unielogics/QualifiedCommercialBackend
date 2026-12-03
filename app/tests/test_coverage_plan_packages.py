"""Real-ORM immutable generation, failure atomicity, exact-file sharing and ACL."""

from __future__ import annotations

import hashlib
import json
from copy import deepcopy
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI, HTTPException
from sqlalchemy import select
from sqlalchemy.orm import selectinload

from app.db import get_db
from app.dealer_os.models import DealerBusiness
from app.deps import get_current_user
from app.enums import Role
from app.models.application_profile import ApplicationProfile
from app.models.bucket import Bucket, BucketFile, BucketNote, BucketShare
from app.models.coverage_plan_package import CoveragePlanPackage
from app.models.notification import Notification
from app.models.public_underwriting_intake import PublicUnderwritingIntake
from app.models.user import User
from app.routers import buckets
from app.routers import coverage_plan_packages as routes
from app.schemas.bucket import (
    BucketAIChatMessageCreate,
    BucketFileAnnotationCreate,
    BucketShareAccessRequest,
    BucketSharedDownloadCreate,
    BucketSharedNoteCreate,
    BucketSharePatch,
)
from app.schemas.coverage_plan_package import CoveragePlanPackageGenerate, CoveragePlanPackageShare
from app.services import coverage_plan_packages as service
from app.services import provenance
from app.tests._sqlite_schema import sqlite_session, sqlite_template


@pytest.fixture(scope="module")
def template_database(tmp_path_factory):
    return sqlite_template(tmp_path_factory, "coverage_plan_packages")


@pytest.fixture
async def db(template_database, tmp_path):
    async with sqlite_session(template_database, tmp_path) as session:
        yield session


async def _file(db, *, training=False):
    bucket = Bucket(name="Example coverage room")
    user = User(name="Example Underwriter", email=f"{uuid4().hex}@example.com", role=Role.SUPER_ADMIN)
    db.add_all([bucket, user])
    await db.flush()
    intake = PublicUnderwritingIntake(bucket_id=bucket.id, token_hash=uuid4().hex, full_name="Example Owner",
        email=f"{uuid4().hex}@example.com", business_name="Example Fabrication LLC", variant="main_street_v1",
        status="reviewing", outcome_status="submitted", intake_state={})
    db.add(intake)
    await db.flush()
    dealer = None
    if training:
        dealer = DealerBusiness(name="Fictional training dealer", is_training=True)
        db.add(dealer)
        await db.flush()
    profile = ApplicationProfile(primary_bucket_id=bucket.id, intake_id=intake.id, vertical="main_street",
        dealer_id=dealer.id if dealer else None, underwriting_status="in_underwriting", financial_plan={
            "updated_at": "2026-12-03T14:00:00+00:00", "new_loan_amount": 50000,
            "new_loan_rate_pct": 8, "new_loan_term_months": 24, "note": "PRIVATE INTERNAL PLAN NOTE"})
    db.add(profile)
    await db.commit()
    return profile, user, bucket


@pytest.fixture
async def env(db, monkeypatch):
    from app.services import coverage_plan_pdf

    profile, user, bucket = await _file(db)
    current = {"snapshot": {"schema_version": 1, "generated_at": "2026-12-03T15:00:00Z",
        "profile_id": str(profile.id), "business_name": "Example Fabrication LLC", "title": "Coverage Plan",
        "plan": {"saved": True, "active": True, "saved_at": "2026-12-03T14:00:00+00:00"},
        "monthly": {"before": 5000, "after": 3000, "relief": 2000, "currency": "USD"}},
        "digest": "a" * 64, "saved_at": "2026-12-03T14:00:00+00:00", "bucket_id": bucket.id,
        "can_generate": True, "unavailable_reason": None}
    objects, deleted, writes = {}, [], []

    async def source(_db, _profile):
        return deepcopy(current)

    def render(snapshot):
        return b"%PDF-1.7\n" + json.dumps(snapshot, sort_keys=True).encode()

    def store(key, pdf):
        objects[key] = pdf
        writes.append(key)
        return "object-version-" + hashlib.sha256(key.encode()).hexdigest()[:12]

    def discard(key, version_id):
        deleted.append((key, version_id))
        objects.pop(key, None)

    def verify(package):
        assert hashlib.sha256(objects[package.s3_key]).hexdigest() == package.pdf_sha256

    monkeypatch.setattr(service, "_build_current", source)
    monkeypatch.setattr(service, "_store", store)
    monkeypatch.setattr(service, "_discard", discard)
    monkeypatch.setattr(service, "_verify_storage", verify)
    monkeypatch.setattr(coverage_plan_pdf, "render_coverage_plan_pdf", render)
    monkeypatch.setattr(buckets, "_bucket_storage_config", lambda: ("example-bucket", "example", "example-kms"))
    return SimpleNamespace(profile=profile, profile_id=profile.id, actor=user, bucket=bucket, current=current,
                           objects=objects, deleted=deleted, writes=writes, render=render, source=source)


def _payload(env, **patch):
    return CoveragePlanPackageGenerate(**{"expected_source_digest": env.current["digest"],
        "expected_saved_plan_updated_at": env.current["saved_at"], "idempotency_key": uuid4(), **patch})


async def _generate(db, env, **patch):
    return await service.generate(db, env.profile, env.actor, _payload(env, **patch))


async def test_versions_are_retained_as_distinct_bucket_files_and_exact_pdf_bytes(db, env):
    first = await _generate(db, env)
    second = await _generate(db, env)
    assert (first["version"], second["version"]) == (1, 2)
    assert first["source_digest"] == second["source_digest"] and first["pdf_sha256"] != second["pdf_sha256"]
    files = list((await db.execute(select(BucketFile))).scalars())
    assert len(files) == 2 and all(file.status == "uploaded" and file.deleted_at is None for file in files)
    assert all(provenance.is_internal_package_output(file) for file in files)
    assert all(file.s3_version_id for file in files)
    listing = await service.list_packages(db, env.profile)
    assert [item["version"] for item in listing["items"]] == [2, 1]
    assert [item["is_latest"] for item in listing["items"]] == [True, False]
    assert all(item["source_status"] == "current" for item in listing["items"])
    name, raw = await service.pdf(db, env.profile, first["id"])
    assert "v1" in name and hashlib.sha256(raw).hexdigest() == first["pdf_sha256"]
    assert json.loads(raw.split(b"\n", 1)[1])["package"]["version"] == 1
    assert len(env.writes) == 2


async def test_same_retry_returns_original_and_changed_request_conflicts_even_after_source_change(db, env):
    request = _payload(env)
    first = await service.generate(db, env.profile, env.actor, request)
    env.current["digest"] = "b" * 64
    replay = await service.generate(db, env.profile, env.actor, request)
    assert replay["id"] == first["id"] and replay["replayed"] is True and replay["source_status"] == "stale"
    assert len(env.writes) == 1
    changed = _payload(env, idempotency_key=request.idempotency_key)
    with pytest.raises(HTTPException) as conflict:
        await service.generate(db, env.profile, env.actor, changed)
    assert conflict.value.status_code == 409 and conflict.value.detail["code"] == "coverage_package_retry_conflict"
    assert len(list((await db.execute(select(CoveragePlanPackage))).scalars())) == 1


@pytest.mark.parametrize("field", ["expected_source_digest", "expected_saved_plan_updated_at"])
async def test_stale_drawer_source_or_saved_plan_timestamp_is_rejected_before_render(db, env, field):
    value = "b" * 64 if field.endswith("digest") else "2026-12-03T13:00:00+00:00"
    with pytest.raises(HTTPException) as conflict:
        await _generate(db, env, **{field: value})
    assert conflict.value.status_code == 409
    assert env.objects == {} and list((await db.execute(select(CoveragePlanPackage))).scalars()) == []


async def test_saved_plan_required_even_with_matching_source_digest(db, env):
    env.current.update(can_generate=False, unavailable_reason="Save the Coverage Plan first.")
    with pytest.raises(HTTPException) as error:
        await _generate(db, env)
    assert error.value.status_code == 409 and env.objects == {}


async def test_source_changed_during_render_has_no_storage_or_history(db, env, monkeypatch):
    from app.services import coverage_plan_pdf

    def changed(snapshot):
        env.current["digest"] = "b" * 64
        return env.render(snapshot)

    monkeypatch.setattr(coverage_plan_pdf, "render_coverage_plan_pdf", changed)
    with pytest.raises(HTTPException) as error:
        await _generate(db, env)
    assert error.value.status_code == 409 and env.writes == []
    assert list((await db.execute(select(CoveragePlanPackage))).scalars()) == []


async def test_renderer_failure_has_safe_error_and_no_phantom_version(db, env, monkeypatch):
    from app.services import coverage_plan_pdf

    monkeypatch.setattr(coverage_plan_pdf, "render_coverage_plan_pdf",
        lambda *_: (_ for _ in ()).throw(ValueError("PRIVATE RENDER DETAILS")))
    with pytest.raises(HTTPException) as error:
        await _generate(db, env)
    assert error.value.status_code == 502 and "PRIVATE" not in str(error.value.detail)
    assert env.writes == [] and list((await db.execute(select(CoveragePlanPackage))).scalars()) == []


async def test_source_changed_during_storage_removes_only_uncommitted_object(db, env, monkeypatch):
    def changed(key, pdf):
        env.objects[key] = pdf
        env.current["digest"] = "b" * 64
        return "exact-uncommitted-version"

    monkeypatch.setattr(service, "_store", changed)
    with pytest.raises(HTTPException) as error:
        await _generate(db, env)
    assert error.value.status_code == 409 and env.objects == {}
    assert len(env.deleted) == 1 and env.deleted[0][1] == "exact-uncommitted-version"
    assert list((await db.execute(select(CoveragePlanPackage))).scalars()) == []
    assert list((await db.execute(select(BucketFile))).scalars()) == []


@pytest.mark.parametrize("failure", ["storage", "commit"])
async def test_storage_or_commit_failure_never_records_phantom_history(db, env, monkeypatch, failure):
    if failure == "storage":
        monkeypatch.setattr(service, "_store", lambda *_: (_ for _ in ()).throw(RuntimeError("fictional storage failure")))
    else:
        monkeypatch.setattr(db, "commit", AsyncMock(side_effect=RuntimeError("fictional commit failure")))
    with pytest.raises(HTTPException) as error:
        await _generate(db, env)
    assert error.value.status_code == 503
    assert list((await db.execute(select(CoveragePlanPackage))).scalars()) == []
    assert list((await db.execute(select(BucketFile))).scalars()) == []
    assert env.objects == {}
    assert len(env.deleted) == (1 if failure == "commit" else 0)


async def test_current_source_failure_preserves_history_and_does_not_write_financial_state(db, env, monkeypatch):
    await _generate(db, env)
    from app.services import financial_cockpit

    # Exercise the real rollback-only helper with an actual AsyncSession.
    original = service._build_current
    monkeypatch.undo()

    async def broken(session, profile):
        profile.industry = "An incidental legacy read seed"
        await session.flush()
        raise ValueError("fictional current-source failure")

    monkeypatch.setattr(financial_cockpit, "load_cockpit", broken)
    listing = await service.list_packages(db, env.profile)
    assert listing["can_generate"] is False and listing["current_source_digest"] is None
    assert len(listing["items"]) == 1 and listing["items"][0]["source_status"] == "unavailable"
    await db.refresh(env.profile)
    assert env.profile.industry is None
    assert original is not service._build_current


@pytest.mark.parametrize("mismatch", ["profile", "bucket", "object", "deleted", "archived"])
async def test_exact_profile_file_bucket_and_deletion_boundaries(db, env, mismatch):
    item = await _generate(db, env)
    file = await db.get(BucketFile, item["bucket_file_id"])
    profile = env.profile
    if mismatch == "profile":
        profile, _, _ = await _file(db)
    elif mismatch == "bucket":
        file.bucket_id = uuid4()
    elif mismatch == "object":
        file.s3_key = "different-file-object.pdf"
    elif mismatch == "deleted":
        file.deleted_at = datetime.now(UTC)
        file.delete_storage_status = "retained_package_artifact"
    else:
        env.bucket.archived_at = datetime.now(UTC)
    await db.flush()
    with pytest.raises(HTTPException) as blocked:
        await service.pdf(db, profile, item["id"])
    assert blocked.value.status_code == 404
    with pytest.raises(HTTPException) as sharing:
        await service.share(db, profile, env.actor, item["id"], CoveragePlanPackageShare(recipient_name="Example Client"))
    assert sharing.value.status_code == 404


async def test_retained_pdf_integrity_failure_never_renders_a_replacement(db, env):
    item = await _generate(db, env)
    package = await db.get(CoveragePlanPackage, item["id"])
    package.pdf_bytes = b"%PDF-CORRUPTED"
    await db.flush()
    with pytest.raises(HTTPException) as error:
        await service.pdf(db, env.profile, item["id"])
    assert error.value.status_code == 409 and len(env.writes) == 1


async def test_old_version_passcode_share_is_exact_and_disables_all_other_capabilities(db, env, monkeypatch):
    first = await _generate(db, env)
    await _generate(db, env)
    link = await service.share(db, env.profile, env.actor, first["id"], CoveragePlanPackageShare(
        recipient_name="Example Client", recipient_email="client@example.com", can_download=True, ttl_days=7))
    share = (await db.execute(select(BucketShare).where(BucketShare.id == link["id"])
        .options(selectinload(BucketShare.files)))).scalar_one()
    assert [file.id for file in share.files] == [first["bucket_file_id"]]
    assert len(link["passcode"]) == 6 and link["passcode"] not in share.passcode_hash
    assert buckets._verify_passcode(link["passcode"], share.passcode_hash)
    assert share.file_delivery_only is True
    assert share.can_preview and share.can_download
    assert not any((share.can_upload, share.can_add_notes, share.can_see_internal_notes, share.can_use_ai_chat,
                    share.can_view_ai_summary, share.can_view_ai_tasks, share.can_propose_tasks))
    signed = []
    monkeypatch.setattr(buckets, "_download_url", lambda key, **values: signed.append((key, values)) or "https://example.test/exact.pdf")
    request = SimpleNamespace(client=None, headers={})
    # Use the existing selected-file delivery path rather than a new public export.
    result = await buckets.shared_file_download(share.token, first["bucket_file_id"],
        BucketSharedDownloadCreate(passcode=link["passcode"]), request, db)
    file = await db.get(BucketFile, first["bucket_file_id"])
    assert result.url == "https://example.test/exact.pdf"
    assert signed[-1][0] == file.s3_key and signed[-1][1]["version_id"] == file.s3_version_id
    with pytest.raises(HTTPException) as wrong:
        await buckets.shared_file_download(share.token, first["bucket_file_id"],
            BucketSharedDownloadCreate(passcode="000000" if link["passcode"] != "000000" else "111111"), request, db)
    assert wrong.value.status_code == 403
    assert list((await db.execute(select(Notification))).scalars()) == []


async def test_delivery_only_read_cannot_expose_room_or_staff_metadata(db, env, monkeypatch):
    item = await _generate(db, env)
    env.bucket.description = "PRIVATE ROOM DETAILS"
    env.bucket.client_name = "PRIVATE CONTACT"
    env.bucket.legal_hold = True
    db.add(BucketNote(bucket_id=env.bucket.id, author_name="PRIVATE STAFF", author_role="super_admin",
        visibility="shared", content="PRIVATE SHARED NOTE"))
    await db.commit()
    link = await service.share(db, env.profile, env.actor, item["id"], CoveragePlanPackageShare(recipient_name="Example Client"))
    token = link["url"].rsplit("/", 1)[-1]
    # Even corrupt capability flags cannot turn this exact-PDF delivery into a room.
    share = await db.get(BucketShare, link["id"])
    for field in ("can_add_notes", "can_upload", "can_see_internal_notes", "can_use_ai_chat",
                  "can_view_ai_summary", "can_view_ai_tasks", "can_propose_tasks"):
        setattr(share, field, True)
    await db.commit()
    monkeypatch.setattr(buckets, "_download_url", lambda *_, **__: "https://example.test/exact.pdf")
    monkeypatch.setattr(buckets, "latest_review", AsyncMock(side_effect=AssertionError("must not load room review")))
    monkeypatch.setattr(buckets, "_file_annotations", AsyncMock(side_effect=AssertionError("must not load room annotations")))
    request = SimpleNamespace(client=None, headers={})
    info = await buckets.share_info(token, db)
    assert info.file_delivery_only and not info.can_use_ai_chat and not info.can_add_notes
    access = await buckets.share_access(token, BucketShareAccessRequest(passcode=link["passcode"]), request, db)
    assert access.share.file_delivery_only and access.share.files == []
    assert access.notes == [] and access.ai_summary is None and access.ai_tasks == []
    assert not access.share.can_upload and not access.share.can_see_internal_notes
    assert access.bucket.description is None and access.bucket.client_name is None and not access.bucket.legal_hold
    assert access.bucket.linked_files == [] and access.bucket.file_names == [] and len(access.files) == 1
    assert access.files[0].id == item["bucket_file_id"] and access.files[0].uploaded_by_email is None
    serialized = json.dumps(access.model_dump(mode="json"))
    assert "PRIVATE" not in serialized and "s3_key" not in serialized and env.actor.email not in serialized
    preview = await buckets.shared_file_review(token, item["bucket_file_id"],
        BucketShareAccessRequest(passcode=link["passcode"]), request, db)
    assert preview.preview_url and preview.annotations == [] and preview.sheets is None
    assert preview.file.s3_key == "" and preview.file.uploaded_by_email is None
    for action in (
        buckets.share_ai_summary(token, request, link["passcode"], db),
        buckets.share_ai_tasks(token, request, link["passcode"], db),
        buckets.share_ai_chat(token, BucketAIChatMessageCreate(message="Private query", passcode=link["passcode"]), request, db),
        buckets.create_shared_note(token, BucketSharedNoteCreate(content="Comment", passcode=link["passcode"]), request, db),
        buckets.create_shared_file_annotation(token, item["bucket_file_id"], BucketFileAnnotationCreate(
            page_number=1, x=0, y=0, width=0.5, height=0.5, comment="Comment", passcode=link["passcode"]), request, db),
    ):
        with pytest.raises(HTTPException) as error:
            await action
        assert error.value.status_code == 403


async def test_delivery_share_generic_patch_can_revoke_but_cannot_broaden(db, env):
    first, second = await _generate(db, env), await _generate(db, env)
    link = await service.share(db, env.profile, env.actor, first["id"], CoveragePlanPackageShare(recipient_name="Example Client"))
    request = SimpleNamespace(client=None, headers={})
    for changes in ({"can_add_notes": True}, {"can_upload": True},
                    {"can_use_ai_chat": True}, {"can_view_ai_summary": True}, {"can_view_ai_tasks": True},
                    {"can_propose_tasks": True}, {"file_ids": [second["bucket_file_id"]]}):
        with pytest.raises(HTTPException) as error:
            await buckets.patch_share(env.bucket.id, link["id"], BucketSharePatch(**changes), request, env.actor, db)
        assert error.value.status_code == 409
    # These fields are not generic patch inputs; extra keys cannot clear the
    # delivery marker or grant the non-editable internal-note permission.
    unchanged = await buckets.patch_share(env.bucket.id, link["id"],
        BucketSharePatch.model_validate({"file_delivery_only": False, "can_see_internal_notes": True}), request, env.actor, db)
    assert unchanged.file_delivery_only and not unchanged.can_see_internal_notes
    result = await buckets.patch_share(env.bucket.id, link["id"], BucketSharePatch(can_download=False, status="revoked"), request, env.actor, db)
    assert result.status == "revoked" and result.can_download is False


@pytest.mark.parametrize("mismatch", ["bucket", "profile_bucket", "key", "version", "hash"])
async def test_existing_delivery_share_rechecks_exact_file_binding(db, env, mismatch):
    item = await _generate(db, env)
    link = await service.share(db, env.profile, env.actor, item["id"], CoveragePlanPackageShare(recipient_name="Example Client"))
    file = await db.get(BucketFile, item["bucket_file_id"])
    if mismatch == "profile_bucket":
        env.profile.primary_bucket_id = uuid4()
    else:
        setattr(file, {"bucket": "bucket_id", "key": "s3_key", "version": "s3_version_id", "hash": "content_hash"}[mismatch],
            uuid4() if mismatch == "bucket" else "different")
    await db.flush()
    with pytest.raises(HTTPException) as error:
        await buckets.shared_file_download(link["url"].rsplit("/", 1)[-1], item["bucket_file_id"],
            BucketSharedDownloadCreate(passcode=link["passcode"]), SimpleNamespace(client=None, headers={}), db)
    assert error.value.status_code == 404


async def test_deleted_file_revokes_existing_share_delivery(db, env):
    item = await _generate(db, env)
    link = await service.share(db, env.profile, env.actor, item["id"], CoveragePlanPackageShare(recipient_name="Example Client"))
    file = await db.get(BucketFile, item["bucket_file_id"])
    file.deleted_at = datetime.now(UTC)
    file.delete_storage_status = "retained_package_artifact"
    await db.flush()
    with pytest.raises(HTTPException) as error:
        await buckets.shared_file_download(link["url"].rsplit("/", 1)[-1], file.id,
            BucketSharedDownloadCreate(passcode=link["passcode"]), SimpleNamespace(client=None, headers={}), db)
    assert error.value.status_code == 404


async def test_storage_verification_failure_creates_no_share(db, env, monkeypatch):
    item = await _generate(db, env)
    monkeypatch.setattr(service, "_verify_storage", lambda *_: (_ for _ in ()).throw(ValueError("different bytes")))
    with pytest.raises(HTTPException) as error:
        await service.share(db, env.profile, env.actor, item["id"], CoveragePlanPackageShare(recipient_name="Example Client"))
    assert error.value.status_code == 503 and list((await db.execute(select(BucketShare))).scalars()) == []


@pytest.mark.parametrize("role", [Role.CLIENT, Role.BROKER, Role.CAPITAL_PARTNER, Role.FIELD_REP])
async def test_non_desk_roles_cannot_generate_read_pdf_or_share(db, env, role):
    env.actor.role = role
    app = FastAPI()
    app.include_router(routes.router)

    async def session():
        yield db

    app.dependency_overrides[get_db] = session
    app.dependency_overrides[get_current_user] = lambda: env.actor
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        base = f"/application-profiles/{env.profile_id}/coverage-plan/packages"
        assert (await client.get(base)).status_code == 403
        assert (await client.post(base, json=_payload(env).model_dump(mode="json"))).status_code == 403
        assert (await client.get(f"{base}/{uuid4()}/pdf")).status_code == 403
        assert (await client.post(f"{base}/{uuid4()}/share", json={"recipient_name": "Example Client"})).status_code == 403


async def test_staff_api_uses_exact_version_and_safe_pdf_response(db, env):
    env.actor.role = Role.LOAN_EXEC
    app = FastAPI()
    app.include_router(routes.router)

    async def session():
        yield db

    app.dependency_overrides[get_db] = session
    app.dependency_overrides[get_current_user] = lambda: env.actor
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        base = f"/application-profiles/{env.profile_id}/coverage-plan/packages"
        metadata = await client.get(base)
        assert metadata.status_code == 200 and metadata.json()["can_generate"]
        created = await client.post(base, json=_payload(env).model_dump(mode="json"))
        assert created.status_code == 201
        item = created.json()
        preview = await client.get(f"{base}/{item['id']}/pdf?download=false")
        assert preview.status_code == 200 and preview.headers["cache-control"] == "no-store"
        assert preview.headers["content-type"] == "application/pdf" and preview.headers["content-disposition"].startswith("inline")
        assert hashlib.sha256(preview.content).hexdigest() == item["pdf_sha256"]
        assert (await client.get(f"{base}/{uuid4()}/pdf")).status_code == 404
        share = await client.post(f"{base}/{item['id']}/share", json={"recipient_name": "Example Client", "can_upload": True})
        assert share.status_code == 422


async def test_training_profile_remains_super_admin_only(db, env):
    profile, actor, _ = await _file(db, training=True)
    actor.role = Role.LOAN_EXEC
    with pytest.raises(HTTPException) as error:
        await routes._profile(db, profile.id, actor)
    assert error.value.status_code == 404
    actor.role = Role.SUPER_ADMIN
    assert (await routes._profile(db, profile.id, actor)).id == profile.id


async def test_real_cockpit_snapshot_ignores_generated_pdf_and_saved_plan_is_required(db, monkeypatch):
    from app.services import coverage_plan_pdf

    profile, actor, _ = await _file(db)
    monkeypatch.setattr(buckets, "_bucket_storage_config", lambda: ("example", "example", "example-kms"))
    monkeypatch.setattr(service, "_store", lambda *_args: "exact-object-version")
    monkeypatch.setattr(coverage_plan_pdf, "render_coverage_plan_pdf", lambda snapshot: b"%PDF-1.7\n" + json.dumps(snapshot).encode())
    first = await service.list_packages(db, profile)
    assert first["can_generate"] and first["saved_plan_updated_at"]
    item = await service.generate(db, profile, actor, CoveragePlanPackageGenerate(
        expected_source_digest=first["current_source_digest"], expected_saved_plan_updated_at=first["saved_plan_updated_at"], idempotency_key=uuid4()))
    second = await service.list_packages(db, profile)
    assert second["current_source_digest"] == first["current_source_digest"]
    assert second["items"][0]["source_status"] == "current"
    assert "PRIVATE INTERNAL PLAN NOTE" not in json.dumps((await service.detail(db, profile, item["id"]))["snapshot"])
    profile.financial_plan = {}
    await db.flush()
    assert not (await service.list_packages(db, profile))["can_generate"]
