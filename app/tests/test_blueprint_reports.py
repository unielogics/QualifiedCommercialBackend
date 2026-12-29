"""Client-safe PDFs, immutable inputs and exact-file accountant grants."""

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import fitz
import pytest
from fastapi import HTTPException

from app.models.blueprint import BlueprintDelivery
from app.models.bucket import BucketShare
from app.services import blueprint_reports as service
from app.services.blueprint_pdf import render_blueprint_pdf


def result(value):
    return SimpleNamespace(scalar_one_or_none=lambda: value)


def test_fingerprint_ignores_poll_timestamps_but_not_policy_or_answers():
    assert service.fingerprint(
        {"checked_at": "one", "a": {"calculated_at": "one", "version": 1}}
    ) == service.fingerprint({"checked_at": "two", "a": {"calculated_at": "two", "version": 1}})
    assert service.fingerprint({"terms_version": 1}) != service.fingerprint({"terms_version": 2})
    assert service.fingerprint({"debt": None}) != service.fingerprint({"debt": 0})


@pytest.mark.parametrize("locale", ["en", "es"])
def test_pdf_is_branded_personalized_paginated_and_uses_program_scenarios(locale):
    current = {
        "status": "preliminary",
        "program_results": [
            {
                "program_key": "term",
                "program_name": "Published term program",
                "criteria_version": 4,
                "terms_version": 3,
                "effective_date": "2026-12-01",
                "scenarios": [{"financing_amount": 50000}, {"financing_amount": 75000}],
                "required_annual_earnings": {"minimum": 30000, "maximum": 42000},
            }
        ],
    }
    report = service.report_copy(
        {
            "annual_revenue": 200000,
            "tax_income": 60000,
            "requested_amount": 75000,
            "has_term_loans": False,
            "more_than_two_mcas": False,
            "debts": [],
        },
        current,
        None,
        locale,
    )
    report["accountant_guide"] += ["Review source evidence and documented earnings. " * 8] * 15
    pdf = render_blueprint_pdf(
        report,
        {"name": "Maria Owner", "business_name": "Example Business"},
        locale,
        datetime(2026, 12, 9, tzinfo=UTC),
    )
    doc = fitz.open(stream=pdf, filetype="pdf")
    text = "\n".join(page.get_text() for page in doc)
    assert len(doc) > 1
    assert "QUALIFIED COMMERCIAL" in text and "Maria Owner" in text and "Example Business" in text
    assert "$50,000 - $75,000" in text
    assert "Policy 4 | Terms 3" in text
    assert "$30,000 - $42,000" in text
    for page in doc:
        for block in page.get_text("blocks"):
            assert block[0] >= 40 and block[2] <= 574
            assert block[1] >= 20 and block[3] <= 760


def test_starter_blueprint_retains_unknowns_and_meaningful_actions():
    report = service.report_copy(
        {
            "tax_income": None,
            "annual_revenue": None,
            "has_term_loans": None,
            "more_than_two_mcas": None,
        },
        {"status": "needs_information", "program_results": []},
        None,
        "en",
    )
    assert report["facts"]["tax_income"] is None
    assert {a["key"] for a in report["actions"]} == {
        "tax",
        "term_loans",
        "mcas",
        "debt",
        "accountant",
    }
    assert report["prospective"] is None


async def test_cross_file_snapshot_never_downloads():
    db = Mock(execute=AsyncMock(return_value=result(None)))
    with pytest.raises(HTTPException) as error:
        await service.pdf_link(db, SimpleNamespace(id=uuid4()), uuid4())
    assert error.value.status_code == 404


async def test_pending_pdf_never_returns_storage_url():
    row = SimpleNamespace(id=uuid4(), pdf_status="queued", pdf_file_id=None)
    db = Mock(execute=AsyncMock(return_value=result(row)))
    data = await service.pdf_link(db, SimpleNamespace(id=uuid4()))
    assert data["status"] == "queued" and "url" not in data


async def test_accountant_grant_contains_only_selected_pdf_and_no_other_capabilities(monkeypatch):
    intake = SimpleNamespace(id=uuid4(), bucket_id=uuid4())
    snapshot = SimpleNamespace(id=uuid4(), pdf_status="ready", pdf_file_id=uuid4())
    file = SimpleNamespace(id=snapshot.pdf_file_id, bucket_id=intake.bucket_id, deleted_at=None)
    # Mapped relationship needs a mapped BucketFile.
    from app.models.bucket import BucketFile

    file = BucketFile(
        id=snapshot.pdf_file_id,
        bucket_id=intake.bucket_id,
        file_name="blueprint.pdf",
        s3_key="private",
        deleted_at=None,
    )
    monkeypatch.setattr(service, "_protect_pin", lambda value: "encrypted-secret")
    db = Mock(
        execute=AsyncMock(side_effect=[result(None), result(None), result(snapshot)]),
        get=AsyncMock(return_value=file),
        flush=AsyncMock(),
    )
    delivery = await service.create_share(
        db, intake, snapshot.id, "Accountant", "CPA@example.com", uuid4()
    )
    grant = next(
        call.args[0] for call in db.add.call_args_list if isinstance(call.args[0], BucketShare)
    )
    assert grant.files == [file] and grant.recipient_email == "cpa@example.com"
    assert grant.file_delivery_only and grant.can_preview and grant.can_download
    assert not any(
        [
            grant.can_upload,
            grant.can_add_notes,
            grant.can_use_ai_chat,
            grant.can_view_ai_summary,
            grant.can_view_ai_tasks,
            grant.can_propose_tasks,
            grant.can_see_internal_notes,
        ]
    )
    assert isinstance(delivery, BlueprintDelivery) and delivery.encrypted_pin == "encrypted-secret"
    assert grant.expires_at > datetime.now(UTC)


async def test_share_retry_cannot_change_recipient_or_snapshot():
    existing = SimpleNamespace(
        snapshot_id=uuid4(), recipient_email="first@example.com", recipient_name="First"
    )
    db = Mock(execute=AsyncMock(side_effect=[result(None), result(existing)]))
    with pytest.raises(HTTPException) as error:
        await service.create_share(
            db,
            SimpleNamespace(id=uuid4()),
            existing.snapshot_id,
            "Second",
            "second@example.com",
            uuid4(),
        )
    assert error.value.status_code == 409


@pytest.mark.parametrize("goal,state", [(20000, "below"), (60000, "within"), (100000, "above")])
def test_goal_comparison_uses_only_supported_program_scenarios(goal, state):
    current = {
        "status": "preliminary",
        "program_results": [
            {
                "scenarios": [{"financing_amount": 50000}, {"financing_amount": 75000}],
                "readiness": {"status": "green", "issues": [{"target": "/settings/private"}]},
            }
        ],
    }
    report = service.report_copy({"requested_amount": goal}, current, None, "en")
    assert report["goal_comparison"]["state"] == state
    assert report["goal_comparison"]["minimum"] == 50000
    assert "/settings/private" not in str(report)
    assert "conditional" in report["summary"]


def test_goal_comparison_stays_pending_when_configuration_or_facts_are_missing():
    report = service.report_copy(
        {"requested_amount": 75000},
        {"status": "needs_information", "program_results": []},
        None,
        "en",
    )
    assert report["goal_comparison"]["state"] == "pending"
    assert report["goal_comparison"]["maximum"] is None


@pytest.mark.parametrize(
    "ledger_status,expected",
    [
        (None, "queued"),
        ("queued", "queued"),
        ("sending", "uncertain"),
        ("uncertain", "uncertain"),
        ("sent", "sent"),
        ("delivered", "sent"),
    ],
)
async def test_recovered_delivery_does_not_repeat_uncertain_provider_handoff(
    monkeypatch, ledger_status, expected
):
    from app import db as database

    delivery = SimpleNamespace(id=uuid4(), status="sending", message_send_id=uuid4(), error=None)
    ledger = SimpleNamespace(status=ledger_status) if ledger_status else None

    def rows(items):
        return SimpleNamespace(scalars=lambda: SimpleNamespace(all=lambda: items))

    db = Mock(
        execute=AsyncMock(side_effect=[rows([]), rows([]), rows([delivery]), rows([])]),
        get=AsyncMock(return_value=ledger),
        commit=AsyncMock(),
    )

    class Factory:
        async def __aenter__(self):
            return db

        async def __aexit__(self, *args):
            return False

    monkeypatch.setattr(database, "SessionLocal", Factory)
    transport = AsyncMock()
    monkeypatch.setattr(service, "_deliver", transport)
    assert await service.drain_pending() == {"pdfs_completed": 0}
    assert delivery.status == expected
    transport.assert_not_awaited()


def test_pdf_contains_company_support_and_dos_donts():
    from app.services.blueprint_pdf import render_preparation_guide

    doc = fitz.open(stream=render_preparation_guide("en"), filetype="pdf")
    text = "\n".join(page.get_text() for page in doc)
    assert "+18623841951" in text and "WhatsApp" not in text
    assert "support@qualifiedcommercial.com" in text and "275 Huyler St" in text
    assert "Do's and don'ts" in text and "DON'T" in text
    assert "Don't count transfers" in text


@pytest.mark.parametrize("locale", ["en", "es"])
@pytest.mark.parametrize(
    "phone, expected",
    [("  (862) 384-1951  ", "(862) 384-1951"), ("+1 202 555 0155", "+1 202 555 0155"), ("", "")],
)
def test_preparation_guide_and_interactive_report_use_safe_contact(locale, phone, expected):
    from app.services.blueprint_pdf import render_preparation_guide

    branding = {"support_phone": phone, "support_email": "desk@example.com"}
    row = SimpleNamespace(
        id=uuid4(), report={"branding": branding}, locale=locale, pdf_file_id=uuid4(),
        pdf_status="ready",
    )
    result = service.snapshot_read(row)
    assert result["report"]["branding"]["support_phone"] == expected
    assert result["report"]["branding"]["support_email"] == "desk@example.com"
    assert result["pdf_file_id"] == str(row.pdf_file_id)
    with fitz.open(stream=render_preparation_guide(locale, branding), filetype="pdf") as doc:
        for page in doc:
            text = page.get_text()
            assert "desk@example.com" in text and "WhatsApp" not in text
            if expected:
                assert expected in text
            else:
                assert "1951" not in text
    assert row.report["branding"]["support_phone"] == phone


def test_future_earnings_target_does_not_imply_overriding_a_lender_amount_limit():
    current = {
        "program_results": [
            {
                "program_key": "limited",
                "program_name": "Limited program",
                "scenarios": [],
                "required_annual_earnings": {
                    "minimum": 987654,
                    "maximum": 1234567,
                    "within_program_amount_limits": False,
                },
            }
        ]
    }
    report = service.report_copy({"requested_amount": 5000000}, current, None, "en")
    doc = fitz.open(
        stream=render_blueprint_pdf(
            report, {"name": "Owner"}, "en", datetime(2026, 12, 9, tzinfo=UTC)
        ),
        filetype="pdf",
    )
    text = "\n".join(page.get_text() for page in doc)
    assert "outside this program's published amount limits" in text
    assert "$987,654" not in text and "$1,234,567" not in text
