"""Exercise the real in-app notification path using only fictional local records."""

from datetime import UTC, datetime
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy import select

from app.config import Settings
from app.dealer_os.models import DealerBusiness
from app.enums import Role
from app.models.application_profile import ApplicationProfile
from app.models.middesk_verify import MiddeskVerifyRun
from app.models.notification import Notification
from app.models.public_underwriting_intake import PublicUnderwritingIntake
from app.models.user import User
from app.services import middesk_verify, notifications
from app.services.middesk_verify_alerts import notify_completion
from app.tests._sqlite_schema import sqlite_session, sqlite_template


@pytest.fixture(scope="module")
def template_database(tmp_path_factory):
    return sqlite_template(tmp_path_factory, "verify_alerts")


@pytest.fixture
async def file(template_database, tmp_path, monkeypatch):
    def unexpected(*args, **kwargs):
        pytest.fail("Unexpected external delivery or provider request")

    monkeypatch.setattr(notifications, "fire_and_forget_push", unexpected)
    monkeypatch.setattr(notifications, "_send_notification_email", unexpected)
    monkeypatch.setattr(middesk_verify, "MiddeskVerifyClient", unexpected)
    async with sqlite_session(template_database, tmp_path) as db:
        intake = PublicUnderwritingIntake(
            id=uuid4(), bucket_id=uuid4(), token_hash=str(uuid4()), full_name="Private Contact",
            email="private@example.test", business_name="Private Widgets LLC",
        )
        profile = ApplicationProfile(id=uuid4(), intake_id=intake.id)
        settings = Settings(
            _env_file=None, middesk_verify_enabled=True, middesk_verify_profile_ids=str(profile.id),
            middesk_production_key="mk_live_noncredential_fixture", middesk_sandbox_profile_ids="",
        )
        monkeypatch.setattr(middesk_verify, "get_settings", lambda: settings)
        admin = User(id=uuid4(), role=Role.SUPER_ADMIN, email="admin@example.test")
        staff = User(id=uuid4(), role=Role.LOAN_EXEC, email="staff@example.test")
        run = MiddeskVerifyRun(
            id=uuid4(), profile_id=profile.id, request_id=uuid4(), requested_by_user_id=admin.id,
            reviewed_digest="fixture", status="needs_review",
            research={"order_claims": {
                "tax_liens": {"requested_by": str(staff.id)},
                "ucc_liens": {"requested_by": str(staff.id)},
                "litigations": {"requested_by": str(admin.id)},
                "web_analysis": {"order_id": str(uuid4())},
                "bankruptcies": {"requested_by": "malformed"},
            }},
        )
        db.add_all([intake, profile, admin, staff, run])
        await db.commit()
        yield SimpleNamespace(
            db=db, intake=intake, profile=profile, admin=admin, staff=staff, run=run, settings=settings,
        )


async def test_group_new_results_by_authorized_requester_in_sync_transaction(file):
    await notify_completion(
        file.db, file.run,
        completed=["verify", "ucc_liens", "tax_liens", "ucc_liens", "litigations"],
    )
    rows = (await file.db.scalars(select(Notification))).all()
    assert len(rows) == 2
    assert {row.recipient_user_id: row.body for row in rows} == {
        file.admin.id: "Business verification · Litigation. Open Underwriting to review.",
        file.staff.id: "Federal and state tax liens · UCC liens. Open Underwriting to review.",
    }
    for row in rows:
        assert row.channels == ["in_app"]
        assert row.event_type == "middesk_research_ready"
        assert row.title == "Middesk results ready"
        assert row.meta == {}
        assert row.target_id == str(file.intake.id)
        assert row.deep_link == f"/files/{file.intake.id}?section=evidence"
    await file.db.rollback()
    assert await file.db.scalar(select(Notification)) is None


@pytest.mark.parametrize("block", [
    "deleted", "suspended", "role", "training", "disabled", "archived", "unlinked",
])
async def test_recheck_requester_and_file_permissions(file, block):
    if block == "deleted":
        file.staff.deleted_at = datetime.now(UTC)
    elif block == "suspended":
        file.staff.account_status = "suspended"
    elif block == "role":
        file.staff.role = Role.CLIENT
    elif block == "training":
        file.profile.dealer_id = uuid4()
        file.db.add(DealerBusiness(id=file.profile.dealer_id, is_training=True, name="Test"))
    elif block == "disabled":
        file.settings.middesk_verify_enabled = False
    elif block == "archived":
        file.intake.archived_at = datetime.now(UTC)
    else:
        file.profile.intake_id = None
    await file.db.commit()
    await notify_completion(file.db, file.run, completed=["tax_liens"])
    assert await file.db.scalar(select(Notification)) is None


async def test_ignore_unattributed_orders_and_support_legacy_ucc(file):
    await notify_completion(file.db, file.run, completed=[])
    await notify_completion(
        file.db, file.run, completed=["web_analysis", "bankruptcies", "industry_classification", "unknown"],
    )
    assert await file.db.scalar(select(Notification)) is None
    file.run.research = None
    file.run.ucc_requested_by_user_id = file.staff.id
    await notify_completion(file.db, file.run, completed=["ucc_liens"])
    row = (await file.db.scalars(select(Notification))).one()
    assert row.recipient_user_id == file.staff.id
    assert row.body == "UCC liens. Open Underwriting to review."
