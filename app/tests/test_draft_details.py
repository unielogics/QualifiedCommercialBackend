"""New fictional contact, mock OTP delivery, real UltraFlex session and secure review."""

from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations

from app.models.concierge import Conversation, DraftSuggestion
from app.models.ultraflex_draft import UltraFlexDraft as Draft
from app.routers import concierge
from app.services.concierge import draft_details, state
from app.services.concierge import draft_suggestion as service
from app.services.sms.optout import record_opt_out
from app.tests.test_draft_suggestion import (
    HELP,
    PATH,
    PHONE,
    PIN,
    START,
    URL,
    _field_contact,
    _flags,
    _migration,
    browser,
    database,  # noqa: F401
    request_data,
    staged_app,  # noqa: F401
    verify,
)

DETAILS = {
    "legal_name": "Fictional Supply & Repairs LLC",
    "amount_requested": 123000,
    "start_month": 7,
    "start_year": 2021,
}
GUIDED = {
    **{key: value for key, value in START.items() if key != "amount_requested"},
    "quick_start": {"first_name": "Avery", "last_name": "Reed", "owner_draft": True},
}


@asynccontextmanager
async def verified_review(staged_app, *, purpose="expansion", locale="en", details=DETAILS, exact=True):  # noqa: F811
    app, db, _, otp = staged_app
    app.include_router(concierge.router, prefix="/api/v1")
    await _field_contact(db)
    data = request_data(enrolled_owner=True, details=details, purpose=purpose)
    assert await service.stage(db, **data)
    await db.commit()
    assert not await service.stage(db, **data)
    item = await db.scalar(sa.select(DraftSuggestion))
    assert item.purpose is None and item.encrypted_details
    assert b"Fictional" not in item.encrypted_details and b"expansion" not in item.encrypted_details
    async with browser(app) as client:
        start = {**GUIDED, "locale": locale}
        if not exact:
            start["contact"] = {"email": "other@example.com", "phone": PHONE}
        started = await client.post(URL + "/start", json=start)
        assert started.status_code == 200, started.text
        assert started.json()["initial_contact"] == GUIDED["quick_start"]
        assert not started.json()["business"] and not started.json()["loan"]
        assert (await client.get(HELP)).status_code == 403
        await verify(client, otp, "sms", code_length=4)
        assert (await client.get(HELP)).status_code == 409
        secured = await client.post(URL + "/pin", json={"pin": PIN})
        assert secured.status_code == 200 and secured.json()["stage"] == "business"
        request = {
            "scope": secured.json()["verification"]["scope"],
            "revision": secured.json()["revision"],
            "locale": locale,
            "action": "review",
            "disclosure_version": "uf-draft-v2",
            "pilot_owner": True,
        }
        prompt = await client.get(HELP)
        assert _flags(prompt.json()) == {"draft_verify_email": True, "draft_details": True}
        assert prompt.json()["suppressed"] is True
        assert "Fictional" not in prompt.text and "123000" not in prompt.text
        assert (await client.post(PATH, json=request)).status_code == 409
        verified = await verify(client, otp, "email")
        request["revision"] = verified["revision"]
        offer = await client.get(HELP)
        assert _flags(offer.json()) == (
            {"draft_suggestion": True, "draft_email_bound": True, "draft_details": True}
            if exact else {}
        )
        assert "Fictional" not in offer.text and "123000" not in offer.text
        assert otp.await_count == 2
        yield SimpleNamespace(client=client, db=db, body=request, otp=otp)


async def decision(x, *, action="accept", **extra):
    result = await x.client.post(PATH, json=x.body)
    assert result.status_code == 200, result.text
    assert result.headers["cache-control"] == "private, no-store"
    review = result.json()
    assert not review["applied"]
    return review, {**x.body, "action": action, "review_id": review["review_id"], **extra}


@pytest.mark.parametrize("locale,remind", [("en", False), ("es", True)])
async def test_review_before_ein_and_apply_without_confirming_or_authorizing(staged_app, locale, remind):  # noqa: F811
    async with verified_review(staged_app, locale=locale) as x:
        review, body = await decision(x, **({"pilot_reminder": True} if remind else {}))
        assert review["details"] == DETAILS and review["purpose"] == "expansion"
        assert not (await x.client.get(URL)).json()["loan"]
        result = await x.client.post(PATH, json=body)
        assert result.status_code == 200 and result.json()["applied"], result.text
        assert result.json()["pilot_reminder"] is remind
        assert result.json()["details"] == DETAILS and result.json()["purpose"] == "expansion"
        saved = (await x.client.get(URL)).json()
        assert saved["revision"] == x.body["revision"] + 1
        assert saved["business"] == {k: v for k, v in DETAILS.items() if k != "amount_requested"}
        assert saved["loan"] == {
            "purpose": "expansion", "use_of_funds": ["expansion"], "amount_requested": "123000",
        }
        assert not saved["business_confirmed"] and not saved["applicant_role"]
        assert not saved["banking_ready"] and saved["stage"] == "business"
        assert (await x.client.post(PATH, json=body)).status_code == 409
        assert _flags((await x.client.get(HELP)).json()) == {}
        assert not await x.db.scalar(sa.select(Conversation.intake_id))
        item = await x.db.get(DraftSuggestion, state.key(PHONE), populate_existing=True)
        assert item.status == "accepted" and item.encrypted_details is None
        assert item.pilot_draft_id == await x.db.scalar(sa.select(Draft.id))
        assert item.contact_binding and item.review_binding and item.disclosure == "uf-draft-v2"
        assert item.pilot_opt_in_at == (item.decided_at if remind else None)
        assert item.pilot_reserved_at is None and item.pilot_revoked_at is None
        assert await service.revoke(x.db, phone_e164=PHONE, now=datetime.now(UTC))
        assert item.pilot_revoked_at is not None


@pytest.mark.parametrize(
    "bad",
    [
        {}, [], {"chat": "free text"}, {"ssn": "123-45-6789"}, {"start_month": True, "start_year": 2020},
        {"start_month": 4}, {"start_year": 2020}, {"start_month": 0, "start_year": 2020},
        {"start_month": 13, "start_year": 2020}, {"start_month": 12, "start_year": 2100},
        {"start_month": 3, "start_year": 1799}, {"start_month": 3.0, "start_year": 2021},
        {"legal_name": "A"}, {"legal_name": "A" * 51}, {"legal_name": "Fictional @ ABC LLC"},
        {"legal_name": "Fictional\nLLC"}, {"legal_name": "Fictional 000-00-0000"},
        {"legal_name": "https://example.test"}, {"legal_name": "example.test"},
        {"legal_name": "000"}, {"legal_name": "Fictional <script>"}, {"legal_name": "My SSN"},
        {"amount_requested": "60000"}, {"amount_requested": True}, {"amount_requested": 49000},
        {"amount_requested": 50001}, {"amount_requested": 251000}, {"amount_requested": 50000.0},
    ],
)
def test_typed_values_only(bad):
    assert not draft_details.valid(bad, datetime.now(UTC))


async def test_staging_private_owner_only_no_raw_intake(staged_app):  # noqa: F811
    app, db, _, otp = staged_app
    app.include_router(concierge.router, prefix="/api/v1")
    assert not await service.stage(db, **request_data(details=DETAILS))
    assert not await service.stage(db, **request_data(details=DETAILS, enrolled_owner=True))
    await _field_contact(db)
    for invalid in (
        {"details": {**DETAILS, "raw": "ignored"}}, {"purpose": "working_capital"},
        {"purpose": None, "details": None}, {"details": {}}, {"enrolled_owner": 1},
    ):
        args = {**request_data(details=DETAILS, enrolled_owner=True), **invalid}
        assert not await service.stage(db, **args)
    async with browser(app) as client:
        for payload in (
            {**GUIDED, "quick_start": {**GUIDED["quick_start"], "owner_draft": 1}},
            {**GUIDED, "quick_start": {**GUIDED["quick_start"], "owner_draft": False}},
            {**GUIDED, "quick_start": {**GUIDED["quick_start"], "business_name": "Fictional"}},
            {**GUIDED, "amount_requested": 50000}, {**GUIDED, "applicant_role": "owner"},
            {**GUIDED, "verification_flow": None}, {**GUIDED, "privacy_acknowledged": False},
            {**GUIDED, "details": DETAILS},
        ):
            result = await client.post(URL + "/start", json=payload)
            assert result.status_code == 422 and "Fictional" not in result.text
        assert (await client.post(PATH, json={"details": DETAILS})).status_code == 422
    assert not await db.scalar(sa.select(DraftSuggestion.recipient_key))
    assert not await db.scalar(sa.select(Draft.id))
    otp.assert_not_called()


async def test_verified_other_address_cannot_review(staged_app):  # noqa: F811
    async with verified_review(staged_app, exact=False) as x:
        assert (await x.client.post(PATH, json=x.body)).status_code == 409


async def test_no_invented_purpose_and_existing_fields_stay_untouched(staged_app):  # noqa: F811
    async with verified_review(staged_app, purpose=None) as x:
        saved = await x.client.patch(URL, json={
            "revision": x.body["revision"],
            "business": {"legal_name": "Already Saved Inc", "dba_name": "Short Name"},
            "loan": {"amount_requested": 99000},
        })
        assert saved.status_code == 200
        x.body["revision"] = saved.json()["revision"]
        review, body = await decision(x)
        assert review["details"] == {"start_month": 7, "start_year": 2021}
        assert "purpose" not in review and "Already Saved" not in str(review)
        accepted = await x.client.post(PATH, json=body)
        assert accepted.status_code == 200 and "purpose" not in accepted.json()
        after = (await x.client.get(URL)).json()
        assert after["business"] == {**saved.json()["business"], **review["details"]}
        assert after["loan"] == saved.json()["loan"] == {"amount_requested": "99000"}


async def test_opt_in_separate_from_review_and_dismissal_scrubs_sealed_inputs(staged_app):  # noqa: F811
    async with verified_review(staged_app) as x:
        for change in (
            {"pilot_owner": False}, {"pilot_owner": 1}, {"pilot_reminder": True},
            {"disclosure_version": "uf-draft-v1"}, {"details": DETAILS}, {"purpose": "expansion"},
        ):
            error = await x.client.post(PATH, json={**x.body, **change})
            assert error.status_code == 422 and "Fictional" not in error.text
        legacy = {**x.body, "disclosure_version": "uf-draft-v1"}
        del legacy["pilot_owner"]
        assert (await x.client.post(PATH, json=legacy)).status_code == 409
        _, body = await decision(x, action="dismiss")
        for change in ({"pilot_reminder": True}, {"action": "accept", "pilot_reminder": 1}):
            assert (await x.client.post(PATH, json={**body, **change})).status_code == 422
        response = await x.client.post(PATH, json=body)
        assert response.status_code == 200 and "details" not in response.json()
        item = await x.db.get(DraftSuggestion, state.key(PHONE), populate_existing=True)
        assert item.status == "dismissed" and item.encrypted_details is None
        assert not (item.pilot_draft_id or item.pilot_opt_in_at)
        assert not (await x.client.get(URL)).json()["business"]


@pytest.mark.parametrize(
    "change", [
        "stop", "withdraw", "ciphertext", "other_event", "revision", "expires", "locale",
        "purpose", "ein", "operator",
    ]
)
async def test_reverify_each_current_choice_and_file_before_apply(staged_app, change):  # noqa: F811
    async with verified_review(staged_app) as x:
        _, body = await decision(x, pilot_reminder=True)
        now = datetime.now(UTC)
        item = await x.db.get(DraftSuggestion, state.key(PHONE), populate_existing=True)
        if change == "stop":
            await record_opt_out(x.db, phone_e164=PHONE)
        elif change == "withdraw":
            assert await service.revoke(x.db, phone_e164=PHONE, now=now)
            assert item.encrypted_details is None
        elif change == "ciphertext":
            item.encrypted_details = item.encrypted_details[1:]
        elif change == "other_event":
            item.event_key = "b" * 64
        elif change == "revision":
            result = await x.client.patch(URL, json={
                "revision": body["revision"], "loan": {"amount_requested": 77000},
            })
            body["revision"] = result.json()["revision"]
        elif change == "expires":
            item.expires_at = now - timedelta(seconds=1)
        elif change == "locale":
            body["locale"] = "es"
        elif change == "ein":
            (await x.db.scalar(sa.select(Draft))).encrypted_tax_id = b"opaque"
        elif change == "operator":
            (await x.db.scalar(sa.select(state.Intake))).business_name = "Independent Edit"
        else:
            item.purpose = "marketing_campaign"
        await x.db.commit()
        response = await x.client.post(PATH, json=body)
        assert response.status_code == 409 and "Fictional" not in response.text
        current = await x.db.get(DraftSuggestion, state.key(PHONE), populate_existing=True)
        assert not (current.pilot_draft_id or current.pilot_opt_in_at)
        assert not (await x.client.get(URL)).json()["business"]


def test_rollback_preserves_pilot_evidence():
    with sa.create_engine("sqlite://").begin() as connection:
        _migration(connection)
        now = datetime.now(UTC)
        connection.execute(DraftSuggestion.__table__.insert().values(
            recipient_key="c" * 64, status="pending", occurred_at=now,
            expires_at=now + service.TTL, encrypted_details=b"synthetic",
        ))
        with Operations.context(MigrationContext.configure(connection)), pytest.raises(RuntimeError):
            _migration_extension()["downgrade"]()


def _migration_extension():
    import runpy
    from pathlib import Path

    path = Path(__file__).resolve().parents[2] / "alembic/versions/0362_owner_draft_details.py"
    return runpy.run_path(str(path))
