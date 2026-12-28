"""Exercise real routes and isolated ORM records without any tracking providers."""

import asyncio
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.config import Settings
from app.deps import get_current_user
from app.enums import Role
from app.models.activity import Activity
from app.models.payments import ActualFundingConfirmation
from app.models.public_underwriting_intake import PublicUnderwritingIntake as Intake
from app.routers import ultraflex_offer as api
from app.services import ultraflex_offer_labels
from app.services.activity_log import INTERNAL_ONLY, kind_visibility
from app.services.file_overview import reporting_period
from app.services.pilot_campaign_attribution import intake_pilot_tags
from app.services.ultraflex_offer import (
    APPLY_CLICK,
    VISIT,
    read_report,
    record_apply_click,
    record_visit,
)
from app.services.ultraflex_offer_labels import initial_campaign, visit_key
from app.services.ultraflex_offer_spend import HEADER, complete_totals, parse_spend, read_spend
from app.tests.test_file_overview import add_file
from app.tests.test_ultraflex_sessions import (
    CONTACT,
    ORIGIN,
    PIN,
    URL,
    browser,
    verify,
)
from app.tests.test_ultraflex_sessions import (
    database as database,
)
from app.tests.test_ultraflex_sessions import (
    staged_app as staged_app,
)

VISITS = "/api/v1/public/ultraflex/offer-visits"
CLICKS = "/api/v1/public/ultraflex/offer-apply-clicks"
RELAY = "https://offers.qualifiedcommercial.com"
REPORT = "/api/v1/admin/ai-underwriter-leads/ultraflex-offer"
NY = "America/New_York"
DAY = date(2026, 12, 3)
PERIOD = reporting_period(DAY, DAY, NY)
STAMP = datetime(2026, 12, 3, 12, tzinfo=UTC)
META = dict(
    utm_source="meta",
    utm_medium="paid_social",
    utm_campaign="ultraflex_retarget",
    utm_content="video_a",
)
FB = META | {"utm_source": "facebook"}
IG = META | {"utm_source": "instagram"}
GOOGLE = dict(
    utm_source="google", utm_medium="cpc", utm_campaign="ultraflex_pmax", utm_content="asset_en"
)
SEARCH = GOOGLE | {"utm_campaign": "ultraflex_search", "utm_content": "core_en"}
CSV = ",".join(HEADER) + "\n"


def line(tags=FB, *, amount="20.15", day=DAY, zone=NY):
    return f"{day},{zone},USD,ultraflex_offer,{','.join(tags.values())},{amount}\n"


@pytest.fixture
async def setup_offer(staged_app, monkeypatch):
    app, db, _, deliveries = staged_app
    settings = SimpleNamespace(
        app_env="test",
        resource_marketing_url=ORIGIN,
        ultraflex_offer_spend_csv="",
        acquisition_spend_csv="",
        ultraflex_offer_relay_enabled=False,
    )
    monkeypatch.setattr(api, "get_settings", lambda: settings)
    monkeypatch.setattr(ultraflex_offer_labels, "get_settings", lambda: settings)
    api._recent.clear()
    user = SimpleNamespace(id=uuid4(), role=Role.SUPER_ADMIN)
    app.dependency_overrides[get_current_user] = lambda: user
    app.include_router(api.router, prefix="/api/v1")
    return app, db, deliveries, settings, user


def entry(tags=FB, locale="en"):
    return {"visit_id": str(uuid4()), "locale": locale, "campaign_attribution": tags}


def start_body(visit):
    return {
        "privacy_acknowledged": True,
        "contact": CONTACT,
        "locale": visit["locale"],
        "campaign_attribution": {
            **visit["campaign_attribution"],
            "offer_visit_id": visit["visit_id"],
        },
        "verification_flow": "sms_first",
    }


@pytest.mark.parametrize("tags", [FB, IG, META, GOOGLE, SEARCH, {}])
async def test_visit_replay_protected_resume_and_private_report(setup_offer, tags):
    app, db, deliveries, settings, _ = setup_offer
    settings.ultraflex_offer_relay_enabled = tags == SEARCH
    headers = {"origin": RELAY if tags == SEARCH else ORIGIN}
    visit = entry(tags, "es")
    async with browser(app) as client, browser(app) as second:
        sent = await client.post(VISITS, json=visit, headers=headers)
        assert sent.status_code == 204 and not sent.content
        assert "no-store" in sent.headers["cache-control"] and "set-cookie" not in sent.headers
        for update in ({}, {"locale": "en"}, {"campaign_attribution": IG}):
            replay = await client.post(VISITS, json=visit | update, headers=headers)
            assert replay.status_code == 204
        recorded = (await db.scalars(select(Activity).where(Activity.kind == VISIT))).one()
        assert recorded.id == visit_key(visit["visit_id"])
        assert recorded.payload == {"locale": "es", "labels": tags}
        assert (
            recorded.request_id
            is recorded.actor_id
            is recorded.client_id
            is recorded.loan_id
            is None
        )
        assert kind_visibility(VISIT) == INTERNAL_ONLY
        period = {
            "date_from": recorded.occurred_at.date().isoformat(),
            "date_to": recorded.occurred_at.date().isoformat(),
            "timezone": "UTC",
        }
        before = (await client.get(REPORT, params=period)).json()["rows"][0]
        assert before["landing_visits"] == 1 and before["application_starts"] == 0
        assert before["apply_clicks"] == 0
        click = {"visit_id": visit["visit_id"]}
        for _ in range(2):
            result = await client.post(CLICKS, json=click, headers=headers)
            assert result.status_code == 204 and not result.content
            assert (
                "no-store" in result.headers["cache-control"] and "set-cookie" not in result.headers
            )
        after = (await client.get(REPORT, params=period)).json()["rows"][0]
        assert after == before | {"apply_clicks": 1}
        assert await db.scalar(select(func.count()).select_from(Intake)) == 0

        started = await client.post(f"{URL}/start", json=start_body(visit))
        assert started.status_code == 200, started.text
        assert visit["visit_id"] not in started.text and recorded.id.hex not in started.text
        await verify(client, deliveries, "sms", code_length=4)
        assert (await client.post(f"{URL}/pin", json={"pin": PIN})).status_code == 200
        challenge = await second.post(f"{URL}/resume", json={"email": CONTACT["email"]})
        assert challenge.status_code == 200
        recovered = await second.post(
            f"{URL}/resume/confirm",
            json={
                "challenge": challenge.json()["challenge"],
                "code": deliveries.call_args.args[-1],
                "pin": PIN,
            },
        )
        assert recovered.status_code == 200, recovered.text
        assert (
            await second.post(
                f"{URL}/start", json=start_body(entry(GOOGLE if tags != GOOGLE else FB))
            )
        ).status_code == 200
        row = (await db.scalars(select(Intake))).one()
        assert row.intake_state["signup_attribution"]["offer_visit_ref"] == recorded.id.hex
        assert intake_pilot_tags(row.intake_state) == (META if tags in (FB, IG) else tags)

        report = await second.get(REPORT, params=period)
        assert report.status_code == 200 and "no-store" in report.headers["cache-control"]
        assert all(
            secret not in report.text
            for secret in (visit["visit_id"], recorded.id.hex, CONTACT["email"], str(row.id))
        )
        assert len(report.json()["rows"]) == 1
        result = report.json()["rows"][0]
        assert result["source"] == tags.get("utm_source", "unattributed")
        assert (
            result["application_starts"] == result["landing_visits"] == result["apply_clicks"] == 1
        )
        assert result["application_submissions"] == result["funding_confirmations"] == 0
        assert result["cost_per_application_start_usd"] is result["spend_usd"] is None


@pytest.mark.parametrize("enabled", [False, True])
async def test_search_visit_requires_isolated_relay_even_when_enabled(setup_offer, enabled):
    app, db, _, settings, _ = setup_offer
    settings.ultraflex_offer_relay_enabled = enabled
    async with browser(app) as client:
        for origin in (ORIGIN, "https://www.qualifiedcommercial.com"):
            for tags in (SEARCH, SEARCH | {"ad_id": "999888777"}):
                result = await client.post(VISITS, json=entry(tags), headers={"origin": origin})
                assert result.status_code == 422 and "999888777" not in result.text
        assert await db.scalar(select(func.count()).select_from(Activity)) == 0


@pytest.mark.parametrize(
    "kind", ["direct", "invalid", "mismatched", "extra", "direct_ad", "disabled"]
)
async def test_direct_search_survives_without_a_matching_clean_receipt(setup_offer, kind):
    app, db, _, settings, _ = setup_offer
    settings.ultraflex_offer_relay_enabled = True
    visit = entry(GOOGLE if kind == "mismatched" else SEARCH)
    body = start_body(visit)
    tags = body["campaign_attribution"] = dict(SEARCH)
    if kind != "direct":
        tags["offer_visit_id"] = "bad" if kind == "invalid" else visit["visit_id"]
    if kind == "extra":
        tags["gclid"] = "canary"
    if kind == "direct_ad":
        tags["ad_id"] = "999888777"
    async with browser(app) as client:
        assert (await client.post(VISITS, json=visit, headers={"origin": RELAY})).status_code == 204
        settings.ultraflex_offer_relay_enabled = kind != "disabled"
        assert (await client.post(f"{URL}/start", json=body)).status_code == 200
    intake = (await db.scalars(select(Intake))).one()
    expected = {"page": "/ultraflex", **SEARCH}
    if kind == "direct_ad":
        expected["ad_metadata"] = {"ad_id": "999888777"}
    key = visit_key(visit["visit_id"])
    if kind == "mismatched":
        # A well-formed nonce is a candidate only. The report verifies its labels.
        expected["offer_visit_ref"] = key.hex
    assert intake.intake_state["signup_attribution"] == expected
    assert intake_pilot_tags(intake.intake_state) == SEARCH
    day = (await db.get(Activity, key)).occurred_at.date()
    (row,) = (await read_report(db, reporting_period(day, day, "UTC"), {})).rows
    assert row.landing_visits == 1 and row.application_starts == 0


@pytest.mark.parametrize("endpoint", [VISITS, CLICKS])
async def test_exact_offer_relay_is_opt_in_for_clean_receipts_only(setup_offer, endpoint):
    app, db, deliveries, settings, _ = setup_offer
    assert Settings.model_fields["ultraflex_offer_relay_enabled"].default is False
    visit = entry(SEARCH)
    body = visit if endpoint == VISITS else {"visit_id": visit["visit_id"]}
    headers = {"origin": RELAY}
    async with browser(app) as client:
        assert (await client.post(endpoint, json=body, headers=headers)).status_code == 403
        settings.ultraflex_offer_relay_enabled = True
        assert api._allowed_origin(ORIGIN)
        assert api._allowed_origin("https://www.qualifiedcommercial.com")
        for origin in (
            "http://offers.qualifiedcommercial.com",
            RELAY + ".invalid",
            RELAY + ":443",
            RELAY + "/",
            RELAY + ", " + ORIGIN,
            "https://audit.qualifiedcommercial.com",
            "null",
        ):
            denied = await client.post(endpoint, json=body, headers={"origin": origin})
            assert denied.status_code == 403
        duplicate = [("origin", RELAY), ("origin", ORIGIN)]
        assert (await client.post(endpoint, json=body, headers=duplicate)).status_code == 403
        for extra in ({"cookie": "private=1"}, {"authorization": "x"}, {"referer": RELAY}):
            denied = await client.post(endpoint, json=body, headers=headers | extra)
            assert denied.status_code == 400
        assert (await client.post(endpoint + "?q=1", json=body, headers=headers)).status_code == 400
        invalid = await client.post(endpoint, json=body | {"gclid": "canary"}, headers=headers)
        assert invalid.status_code == 422 and "canary" not in invalid.text
        if endpoint == VISITS:
            for labels in (SEARCH, GOOGLE, IG):
                extra = entry({**labels, "ad_id": "999888777"})
                denied = await client.post(endpoint, json=extra, headers=headers)
                assert denied.status_code == 422 and "999888777" not in denied.text
        denied = await client.post(f"{URL}/start", json=start_body(visit), headers=headers)
        assert denied.status_code == 403
        assert await db.scalar(select(func.count()).select_from(Intake)) == 0
        assert await db.scalar(select(func.count()).select_from(Activity)) == 0
        for base in (ORIGIN, "https://www.qualifiedcommercial.com"):
            settings.resource_marketing_url = base
            accepted = await client.post(endpoint, json=body, headers=headers)
            assert accepted.status_code == 204 and not accepted.content
            assert "no-store" in accepted.headers["cache-control"]
            assert "set-cookie" not in accepted.headers
        assert await db.scalar(select(func.count()).select_from(Activity)) == 1
        for base in ("http://localhost:1234", RELAY, "https://example.invalid"):
            settings.resource_marketing_url = base
            assert (await client.post(endpoint, json=body, headers=headers)).status_code == 403
        deliveries.assert_not_awaited()


async def test_receipts_are_bounded_before_shared_financial_dependencies(setup_offer):
    from fastapi import Depends, FastAPI, Request

    from app.db import get_db
    from app.services.blueprint_capabilities import guard

    original, _, _, _, _ = setup_offer
    app = FastAPI()
    app.dependency_overrides[get_db] = original.dependency_overrides[get_db]
    inspected = []

    async def observe(request: Request):
        inspected.append(await request.json())

    app.include_router(
        api.router, prefix="/api/v1", dependencies=[Depends(observe), Depends(guard)]
    )

    async def oversized():
        yield b"x" * 1024
        yield b"x"
        raise AssertionError("The handler must stop reading when it crosses the cap")

    async with browser(app) as client:
        headers = {"content-type": "application/json"}
        for endpoint in (VISITS, CLICKS):
            result = await client.post(endpoint, content=oversized(), headers=headers)
            assert result.status_code == 413
            assert (
                await client.post(endpoint, json={"intake_id": str(uuid4())})
            ).status_code == 422
        assert not inspected
        valid = entry()
        assert (await client.post(VISITS, json=valid)).status_code == 204
        assert (await client.post(CLICKS, json=valid)).status_code == 422
        click = {"visit_id": valid["visit_id"]}
        assert (await client.post(CLICKS, json=click)).status_code == 204
        assert inspected == [valid, click]


async def test_apply_click_is_private_and_cannot_create_or_relabel_a_visit(setup_offer):
    app, db, deliveries, *_ = setup_offer
    visit = entry(IG, "es")
    click = {"visit_id": visit["visit_id"]}
    canary = "sensitive@example.com"
    async with browser(app) as client:
        for extra in (
            {"email": canary},
            {"visit_id": canary},
            {"locale": "es"},
            {"file": "X"},
            {"campaign_attribution": FB},
            {"gclid": canary},
            {"fbclid": canary},
            {"visit_id": None},
            {"visit_id": "00000000-0000-0000-0000-000000000000"},
            {"visit_id": str(uuid4()).upper()},
        ):
            invalid = await client.post(CLICKS, json=click | extra)
            assert invalid.status_code == 422 and canary not in invalid.text
        duplicate = (
            '{"visit_id":"' + visit["visit_id"] + '","visit_id":"' + visit["visit_id"] + '"}'
        )
        headers = {"content-type": "application/json"}
        assert (await client.post(CLICKS, content=duplicate, headers=headers)).status_code == 422
        assert (await client.post(CLICKS, content=duplicate)).status_code == 415
        assert (await client.post(CLICKS + "?a=1", json=click)).status_code == 400
        for extra in ({"cookie": "private=1"}, {"authorization": "example"}, {"referer": ORIGIN}):
            assert (await client.post(CLICKS, json=click, headers=extra)).status_code == 400
        assert (
            await client.post(CLICKS, json=click, headers={"origin": "https://invalid.example"})
        ).status_code == 403
        assert await db.scalar(select(func.count()).select_from(Activity)) == 0

        # A fast click may beat the visit. Count it only after a matching visit arrives.
        assert (await client.post(CLICKS, json=click)).status_code == 204
        stored = (await db.scalars(select(Activity))).one()
        assert stored.kind == APPLY_CLICK and kind_visibility(APPLY_CLICK) == INTERNAL_ONLY
        assert stored.payload is stored.actor_id is stored.request_id is None
        assert stored.loan_id is stored.client_id is None
        assert str(stored.id) != visit["visit_id"] and stored.id != visit_key(visit["visit_id"])
        day = stored.occurred_at.date()
        period = reporting_period(day - timedelta(days=1), day + timedelta(days=1), "UTC")
        assert (await read_report(db, period, {})).rows == []
        assert (await client.post(VISITS, json=visit)).status_code == 204
        assert (
            await client.post(VISITS, json=visit | {"campaign_attribution": FB})
        ).status_code == 204
        (row,) = (await read_report(db, period, {})).rows
        assert row.source == "instagram" and row.landing_visits == row.apply_clicks == 1
        assert (
            row.application_starts == row.application_submissions == row.funding_confirmations == 0
        )
        assert await db.scalar(select(func.count()).select_from(Intake)) == 0
        deliveries.assert_not_awaited()


async def test_invalid_visits_are_discarded_without_echo_or_application_side_effects(setup_offer):
    app, db, _, settings, _ = setup_offer
    canary = "sensitive@example.com"
    payload = entry()
    async with browser(app) as client:
        for bad in (
            {"email": canary},
            {"visit_id": canary},
            {"locale": "pt"},
            {"visit_id": str(uuid4()).upper()},
            {"campaign_attribution": FB | {"gclid": canary}},
            {"campaign_attribution": {"utm_source": "facebook"}},
            {"campaign_attribution": IG | {"utm_content": "asset_en"}},
            {"campaign_attribution": GOOGLE | {"utm_source": "instagram"}},
            {"campaign_attribution": GOOGLE | {"utm_content": "asset_es"}},
            {"campaign_attribution": SEARCH | {"utm_content": "asset_en"}},
            {"campaign_attribution": SEARCH | {"utm_source": "facebook"}},
            {"campaign_attribution": SEARCH | {"utm_campaign": "ultraflex_pmax"}},
            {"campaign_attribution": SEARCH | {"utm_medium": "paid_social"}},
            {"campaign_attribution": SEARCH | {"utm_content": "core_es"}},
            {"campaign_attribution": SEARCH | {"utm_content ": "core_en"}},
            {"campaign_attribution": SEARCH | {"gclid": canary}},
            {"campaign_attribution": SEARCH | {"utm_campaign": "funding_playbook"}},
            {
                "campaign_attribution": META
                | {"utm_campaign": "underwriting_secrets", "utm_content": "earnings_gap"}
            },
            {"campaign_attribution": None},
        ):
            answer = await client.post(VISITS, json=payload | bad)
            assert answer.status_code == 422 and canary not in answer.text
        headers = {"content-type": "application/json"}
        assert (
            await client.post(VISITS, content=b'{"visit_id":"x","visit_id":"y"}', headers=headers)
        ).status_code == 422
        assert (await client.post(VISITS, content="x" * 1025, headers=headers)).status_code == 413
        assert (await client.post(VISITS, content="wrong")).status_code == 415
        for extra in ({"cookie": "private=1"}, {"authorization": "example"}, {"referer": ORIGIN}):
            assert (await client.post(VISITS, json=payload, headers=extra)).status_code == 400
        assert (await client.post(VISITS + "?q=1", json=payload)).status_code == 400
        for origin in (
            "",
            "https://www.qualifiedcommercial.com.invalid",
            "http://localhost:1234",
            "null",
        ):
            assert (
                await client.post(VISITS, headers={"origin": origin}, json=payload)
            ).status_code == 403
        assert await db.scalar(select(func.count()).select_from(Activity)) == 0
        assert await db.scalar(select(func.count()).select_from(Intake)) == 0
        assert (
            await client.post(
                VISITS, headers={"origin": "https://www.qualifiedcommercial.com"}, json=payload
            )
        ).status_code == 204
        settings.resource_marketing_url = "http://localhost:1234"
        settings.app_env = "production"
        assert not api._allowed_origin(settings.resource_marketing_url)
        settings.app_env = "test"
        assert api._allowed_origin(settings.resource_marketing_url)


async def test_access_is_staff_only_and_spend_is_never_a_public_input(setup_offer, tmp_path):
    app, _, _, settings, user = setup_offer
    snapshot = tmp_path / "offer.csv"
    snapshot.write_text(CSV + line(GOOGLE), encoding="utf-8")
    settings.ultraflex_offer_spend_csv = str(snapshot)
    async with browser(app) as client:
        params = {"date_from": str(DAY), "date_to": str(DAY), "timezone": NY}
        for role in (Role.CLIENT, Role.BROKER, Role.DEALER_PARTNER, Role.LENDER):
            user.role = role
            denied = await client.get(REPORT, params=params)
            assert denied.status_code == 403 and "asset_en" not in denied.text
        for role in (Role.LOAN_EXEC, Role.SUPER_ADMIN):
            user.role = role
            response = await client.get(REPORT, params=params | {"spend_usd": "888"})
            assert response.status_code == 200
            (result,) = response.json()["rows"]
            assert result["source"] == "google" and result["spend_usd"] == 20.15
            assert result["apply_clicks"] == 0
            assert (
                result["cost_per_application_start_usd"] is None
                and result["application_starts"] == 0
            )
        assert (
            await client.get(REPORT, params=params | {"timezone": "nowhere"})
        ).status_code == 422
        assert (
            await client.get(REPORT, params=params | {"date_to": "2026-11-01"})
        ).status_code == 422


async def test_concurrent_posts_record_one_statement_per_receipt(tmp_path, database):
    import shutil

    path = tmp_path / "concurrent.db"
    shutil.copy(database, path)
    engine = create_async_engine(f"sqlite+aiosqlite:///{path}")
    sessions = async_sessionmaker(engine)
    key = visit_key(str(uuid4()))

    async def send():
        async with sessions.begin() as db:
            await record_visit(db, key, "en", FB)
            await record_apply_click(db, key)

    try:
        await asyncio.gather(*(send() for _ in range(6)))
        async with sessions() as db:
            assert (
                await db.scalar(
                    select(func.count()).select_from(Activity).where(Activity.kind == APPLY_CLICK)
                )
                == 1
            )
            assert (
                await db.scalar(
                    select(func.count()).select_from(Activity).where(Activity.kind == VISIT)
                )
                == 1
            )
    finally:
        await engine.dispose()


async def landing(db, tags=FB, stamp=STAMP):
    nonce = str(uuid4())
    key = visit_key(nonce)
    await record_visit(db, key, "en", tags)
    record = await db.get(Activity, key)
    record.occurred_at = stamp
    return nonce


async def staged_file(db, nonce, tags=FB, stamp=STAMP, submitted=False, **state):
    initial = initial_campaign({**tags, "offer_visit_id": nonce})
    state = {"experience_mode": "ultraflex_staged", "signup_attribution": initial, **state}
    if submitted:
        state["ultraflex_application"] = {"submitted_at": "2026-12-09T12:00:00+00:00"}
    row, _, profile = await add_file(db, intake_state=state, profile_status="approved")
    row.created_at = stamp
    return profile


@pytest.mark.parametrize("bad_marker", [0, "false", "not_boolean", []])
async def test_malformed_manual_marker_withholds_only_the_bank_metric(setup_offer, bad_marker):
    _, db, *_ = setup_offer
    nonce = await landing(db)
    await staged_file(
        db,
        nonce,
        ultraflex_application={
            "submitted_at": "2026-12-09T12:00:00+00:00",
            "manual_review": bad_marker,
            "bank_outcome": "prequalified",
            "evidence": {"assessment": {"status": "pass"}},
        },
    )
    await db.commit()
    (row,) = (await read_report(db, PERIOD, parse_spend(CSV + line(), PERIOD))).rows
    assert row.application_submissions == 1 and row.cost_per_submission_usd == 20.15
    assert row.bank_prequalified_submissions is None
    assert row.cost_per_bank_prequalified_submission_usd is None


async def test_bank_prequalified_cost_requires_a_verified_final_pass(setup_offer):
    _, db, *_ = setup_offer
    nonce = await landing(db)
    final = {
        "submitted_at": "2026-12-09T12:00:00+00:00",
        "bank_outcome": "prequalified",
        "manual_review": False,
        "evidence": {"assessment": {"status": "pass", "private": "excluded"}},
    }
    # The final bank-screen pass is separate from starts, manual submissions,
    # later staff releases and funding. A draft bank screen alone never counts.
    await staged_file(db, nonce, ultraflex_application=final)
    await staged_file(db, nonce, ultraflex_application=final | {"manual_review": True})
    await staged_file(
        db, nonce, ultraflex_application=final | {"release": {"at": final["submitted_at"]}}
    )
    await staged_file(db, nonce, ultraflex_application=final | {"submitted_at": None})
    await db.commit()
    spend = parse_spend(CSV + line(amount="36.00"), PERIOD)
    report = await read_report(db, PERIOD, spend)
    (row,) = report.rows
    assert (row.application_starts, row.application_submissions) == (4, 3)
    assert row.bank_prequalified_submissions == 1 and row.funding_confirmations == 0
    assert row.cost_per_application_start_usd == 9
    assert row.cost_per_submission_usd == 12
    assert row.cost_per_bank_prequalified_submission_usd == 36
    assert row.cost_per_funded_usd is None
    assert row.model_dump()["cost_per_lead_usd"] == row.cost_per_application_start_usd
    assert "excluded" not in report.model_dump_json()
    (unpriced,) = (await read_report(db, PERIOD, {})).rows
    assert unpriced.bank_prequalified_submissions == 1
    assert unpriced.cost_per_bank_prequalified_submission_usd is None
    # Partial coverage must not produce an apparently complete cost.
    await staged_file(db, nonce, ultraflex_application=final | {"evidence": {}})
    await db.commit()
    (partial,) = (await read_report(db, PERIOD, spend)).rows
    assert partial.application_submissions == 4 and partial.cost_per_submission_usd == 9
    assert partial.bank_prequalified_submissions is None
    assert partial.cost_per_bank_prequalified_submission_usd is None


@pytest.mark.parametrize("offset,expected", [(-301, 0), (-300, 1), (60, 1), (1799, 1), (1800, 0)])
async def test_apply_click_uses_landing_day_window_and_never_counts_files(
    setup_offer, offset, expected
):
    _, db, *_ = setup_offer
    late = PERIOD.ends_before - timedelta(seconds=30)
    nonce = await landing(db, stamp=late)
    key = visit_key(nonce)
    await record_apply_click(db, key)
    clicked = (await db.scalars(select(Activity).where(Activity.kind == APPLY_CLICK))).one()
    clicked.occurred_at = late + timedelta(seconds=offset)
    await staged_file(db, nonce, stamp=late, submitted=True)
    await staged_file(db, nonce, stamp=late)
    await db.commit()
    await record_apply_click(db, key)
    (row,) = (await read_report(db, PERIOD, parse_spend(CSV + line(), PERIOD))).rows
    assert row.apply_clicks == expected
    assert (row.landing_visits, row.application_starts, row.application_submissions) == (1, 2, 1)
    assert row.cost_per_application_start_usd == 10.08 and row.cost_per_submission_usd == 20.15
    tomorrow = DAY + timedelta(days=1)
    assert (await read_report(db, reporting_period(tomorrow, tomorrow, NY), {})).rows == []


def fund(db, profile, *, version=1, superseded=False):
    db.add(
        ActualFundingConfirmation(
            application_profile_id=profile.id,
            version=version,
            actual_funding_date=date(2026, 12, 12),
            actual_funded_amount=25000,
            funding_party_name="Synthetic",
            confirmed_at=STAMP + timedelta(days=9),
            superseded_at=STAMP + timedelta(days=10) if superseded else None,
        )
    )


async def test_cohorts_keyed_to_landing_day_and_current_confirmation_only(setup_offer):
    _, db, *_ = setup_offer
    late = PERIOD.ends_before - timedelta(minutes=1)
    nonce = await landing(db, stamp=late)
    confirmed = await staged_file(db, nonce, stamp=late + timedelta(minutes=2), submitted=True)
    fund(db, confirmed, superseded=True)
    fund(db, confirmed, version=2)
    older = await staged_file(db, await landing(db), submitted=True)
    fund(db, older, superseded=True)
    await staged_file(db, await landing(db))  # Approval alone is not funding.
    await landing(db)
    await staged_file(db, await landing(db, IG), IG)
    await staged_file(db, await landing(db, GOOGLE), GOOGLE, submitted=True)
    for stamp in (PERIOD.starts_at - timedelta(seconds=1), PERIOD.ends_before):
        await staged_file(db, await landing(db, stamp=stamp), stamp=stamp, submitted=True)
    await db.commit()
    spend = parse_spend(
        CSV + line() + line(IG, amount="0.00") + line(GOOGLE, amount="1.25"), PERIOD
    )
    report = await read_report(db, PERIOD, spend)
    result = {row.source: row for row in report.rows}
    assert set(result) == {"facebook", "instagram", "google"}
    row = result["facebook"]
    assert (
        row.landing_visits,
        row.application_starts,
        row.application_submissions,
        row.funding_confirmations,
    ) == (4, 3, 2, 1)
    assert (
        row.spend_usd,
        row.cost_per_application_start_usd,
        row.cost_per_submission_usd,
        row.cost_per_funded_usd,
    ) == (20.15, 6.72, 10.08, 20.15)
    assert result["instagram"].cost_per_application_start_usd == 0
    assert result["instagram"].cost_per_submission_usd is None
    assert result["google"].cost_per_submission_usd == 1.25
    assert result["google"].cost_per_funded_usd is None
    other_day = DAY + timedelta(days=1)
    (next_day,) = (await read_report(db, reporting_period(other_day, other_day, NY), {})).rows
    assert next_day.application_starts == 1
    assert next_day.funding_confirmations == 0
    assert await read_report(db, PERIOD, spend) == report


async def test_no_reattribution_across_creative_placement_window_or_missing_visit(setup_offer):
    _, db, *_ = setup_offer
    nonce = await landing(db)
    for tags in (IG, META, GOOGLE, {}, FB | {"utm_content": "image_b"}):
        await staged_file(db, nonce, tags, submitted=True)
    await staged_file(db, nonce, blueprint={})
    await staged_file(db, nonce, experience_mode="unrelated")
    await staged_file(db, str(uuid4()))
    await staged_file(db, nonce, stamp=STAMP + timedelta(minutes=30))
    await staged_file(db, nonce, stamp=STAMP - timedelta(minutes=5, seconds=1))
    await staged_file(db, nonce, stamp=STAMP - timedelta(minutes=5))
    await staged_file(db, nonce, stamp=STAMP + timedelta(minutes=29, seconds=59))
    await db.commit()
    (row,) = (await read_report(db, PERIOD, {})).rows
    assert (row.landing_visits, row.application_starts, row.application_submissions) == (1, 2, 0)


async def test_search_spend_and_milestones_exclude_direct_pmax_and_unlinked_files(
    setup_offer, tmp_path
):
    app, db, _, settings, _ = setup_offer
    settings.ultraflex_offer_relay_enabled = True
    first = await landing(db, SEARCH)
    second = await landing(db, SEARCH)
    pmax = await landing(db, GOOGLE)
    funded = await staged_file(db, first, SEARCH, submitted=True)
    fund(db, funded)
    await staged_file(db, second, SEARCH)
    await staged_file(db, pmax, GOOGLE, submitted=True)
    await staged_file(db, pmax, SEARCH, submitted=True)
    await staged_file(db, first, GOOGLE, submitted=True)
    await staged_file(db, first, SEARCH, submitted=True, blueprint={})
    await staged_file(db, first, SEARCH, submitted=True, stamp=STAMP + timedelta(minutes=30))
    await staged_file(db, None, SEARCH, submitted=True)
    await db.commit()
    # A rollback blocks new Search receipts without erasing earlier cohorts.
    settings.ultraflex_offer_relay_enabled = False
    snapshot = tmp_path / "spend.csv"
    snapshot.write_text(CSV + line(SEARCH) + line(GOOGLE, amount="1.25"), encoding="utf-8")
    settings.ultraflex_offer_spend_csv = str(snapshot)
    async with browser(app) as client:
        params = {"date_from": str(DAY), "date_to": str(DAY), "timezone": NY}
        response = await client.get(REPORT, params=params)
        assert response.status_code == 200
        rows = {row["campaign"]: row for row in response.json()["rows"]}
        assert set(rows) == {"ultraflex_search", "ultraflex_pmax"}
        row = rows["ultraflex_search"]
        assert row["content"] == "core_en"
        assert row["landing_visits"] == row["application_starts"] == 2
        assert row["application_submissions"] == row["funding_confirmations"] == 1
        assert (
            row["spend_usd"]
            == row["cost_per_funded_usd"]
            == row["cost_per_submission_usd"]
            == 20.15
        )
        assert row["cost_per_application_start_usd"] == 10.08
        sibling = rows["ultraflex_pmax"]
        assert sibling["content"] == "asset_en"
        assert (
            sibling["landing_visits"]
            == sibling["application_starts"]
            == sibling["application_submissions"]
            == 1
        )
        assert sibling["spend_usd"] == sibling["cost_per_application_start_usd"] == 1.25
        assert sibling["funding_confirmations"] == 0


@pytest.mark.parametrize("malformed", [None, "anything", str(uuid4())])
async def test_optional_missing_or_unmatched_receipt_never_blocks_normal_start(
    setup_offer, malformed
):
    app, db, *_ = setup_offer
    visit = entry()
    visit["visit_id"] = malformed
    async with browser(app) as client:
        assert (await client.post(f"{URL}/start", json=start_body(visit))).status_code == 200
    intake = (await db.scalars(select(Intake))).one()
    assert intake_pilot_tags(intake.intake_state) == META
    assert intake.intake_state["signup_attribution"]["offer_source"] == "facebook"
    assert (await read_report(db, PERIOD, {})).rows == []


@pytest.mark.parametrize("tags", [IG, SEARCH])
async def test_first_legacy_receipt_is_only_start_and_submission_no_vendor_metadata(
    setup_offer, monkeypatch, tags
):
    from unittest.mock import AsyncMock

    from fastapi import Response

    from app.routers import small_business_loans as loans
    from app.tests.test_small_business_loan_requests import (
        fast_capital_capture,
        form,
        migrate,
        request,
    )

    app, db, _, settings, _ = setup_offer
    settings.ultraflex_offer_relay_enabled = tags == SEARCH
    await db.run_sync(migrate)
    loans._STARTS.clear()
    monkeypatch.setattr(loans, "get_settings", lambda: SimpleNamespace(quidity_public_enabled=True))
    encrypt = AsyncMock(return_value=b"synthetic-cipher-test")
    dispatch = AsyncMock()
    monkeypatch.setattr(loans.quidity_submissions, "encrypt", encrypt)
    monkeypatch.setattr(loans.quidity_submissions, "dispatch", dispatch)
    monkeypatch.setattr(loans.quidity_submissions.quidity_client, "environment", lambda: "sandbox")

    ad_fields = {"adset_id": "562898", "ad_id": "778899001122334455"}
    visit = entry(tags | ad_fields if tags == IG else tags, "es")
    async with browser(app) as client:
        headers = {"origin": RELAY if tags == SEARCH else ORIGIN}
        assert (await client.post(VISITS, json=visit, headers=headers)).status_code == 204
    payload = form(
        campaign_attribution=start_body(visit)["campaign_attribution"],
        quidity_application=fast_capital_capture(),
        quidity_consent=True,
    )
    receipt = await loans.receive(payload, request(), Response(), db)
    stale = form(
        **(
            payload.model_dump()
            | {"campaign_attribution": start_body(entry(GOOGLE))["campaign_attribution"]}
        )
    )
    assert await loans.receive(stale, request(), Response(), db) == receipt
    intake = (await db.scalars(select(Intake))).one()
    stored = intake.intake_state["signup_attribution"]
    assert stored.get("offer_source") == ("instagram" if tags == IG else None)
    assert stored.get("ad_metadata") == (ad_fields if tags == IG else None)
    assert intake_pilot_tags(intake.intake_state) == (META if tags == IG else SEARCH)
    dispatch.assert_awaited_once()
    assert encrypt.await_count
    for private in (
        visit["visit_id"],
        visit_key(visit["visit_id"]).hex,
        ad_fields["ad_id"],
        "ad_metadata",
        "utm_campaign",
        "offer_source",
        "offer_visit_ref",
    ):
        assert private not in str(encrypt.await_args_list)
        assert private not in str(dispatch.await_args_list)
        assert private not in str(intake.intake_state["small_business_loan_facts"])
        assert private not in str(receipt)
    stamp = (await db.get(Activity, visit_key(visit["visit_id"]))).occurred_at.date()
    report = await read_report(db, reporting_period(stamp, stamp, "UTC"), {})
    (row,) = report.rows
    assert row.source == tags["utm_source"] and row.campaign == tags["utm_campaign"]
    assert row.bank_prequalified_submissions is None
    assert row.cost_per_bank_prequalified_submission_usd is None
    assert (
        row.landing_visits,
        row.application_starts,
        row.application_submissions,
        row.funding_confirmations,
    ) == (1, 1, 1, 0)


@pytest.mark.parametrize(
    "bad",
    [
        line() + line(),
        line() + line(META),
        line() + line(IG, zone="UTC"),
        line().replace("USD", "EUR"),
        line().replace("ultraflex_offer", "ultraflex"),
        line(day="2026-12-33"),
        line(amount="1.001"),
        line(amount="-1.00"),
        line(amount="=123"),
        line(amount="NaN"),
        line(GOOGLE | {"utm_content": "asset_es"}),
        line(SEARCH | {"utm_content": "asset_en"}),
        line(SEARCH | {"utm_campaign": "ultraflex_pmax"}),
        line(SEARCH).replace("ultraflex_offer", "ultraflex"),
        line(SEARCH) + line(SEARCH),
        line(FB | {"utm_source": "ig"}),
        line(IG | {"utm_medium": "cpc"}),
        "sensitive\n",
    ],
)
def test_ambiguous_or_invalid_daily_spend_withholds_all_costs(bad, tmp_path):
    file = tmp_path / "daily.csv"
    file.write_text(CSV + bad, encoding="utf-8")
    with pytest.raises(ValueError):
        parse_spend(CSV + bad, PERIOD)
    assert read_spend(str(file), PERIOD) == {}


def test_daily_completeness_destination_source_clock_and_conflicting_precision():
    tomorrow = DAY + timedelta(days=1)
    two_days = reporting_period(DAY, tomorrow, NY)
    key = tuple(FB.values())
    clean = CSV + line() + line(day=tomorrow, amount="0.00")
    assert complete_totals(parse_spend(clean, two_days), two_days, set()) == {key: Decimal("20.15")}
    assert complete_totals(parse_spend(CSV + line(), two_days), two_days, set()) == {}
    assert parse_spend(CSV + line(zone="UTC"), PERIOD) == {}
    assert (
        complete_totals(parse_spend(clean, two_days), two_days, {(DAY, tuple(META.values()))}) == {}
    )
    assert complete_totals(parse_spend(CSV + line(META), PERIOD), PERIOD, {(DAY, key)}) == {}
    assert read_spend("", PERIOD) == {}
    assert read_spend("relative.csv", PERIOD) == {}
