"""Exercise publication, per-account visibility and bank-initiated ACH reporting."""

# ruff: noqa: F811
from io import BytesIO

import pytest
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from fastapi import HTTPException
from pypdf import PdfReader
from sqlalchemy import select

from app.enums import Role
from app.models.loan_portal import LoanTransferInstructions, LoanWireReport
from app.models.loan_portal_payments import LoanPortalPayment
from app.services import secure_ssns
from app.tests.test_loan_portal_api import (
    confirmation,
    current,
    data,
    db,  # noqa: F401
    image,
    policy,
    portal,  # noqa: F401
    send,
    template,  # noqa: F401
)

WIRE = "Demo Bank\nAddress: Example Street\nWire 0000000\nMemo: sample"
ACH = "Demo Bank\nACH: 000000001\nAccount: 000000000"


@pytest.fixture(autouse=True)
def encryption(monkeypatch):
    keys = {}

    def get_key(profile_id, *, create):
        if create and profile_id not in keys:
            keys[profile_id] = AESGCM(AESGCM.generate_key(bit_length=256))
        return keys[profile_id]

    monkeypatch.setattr(secure_ssns, "_file_cipher", get_key)


def payload(**options):
    return dict(version=0, wire=WIRE, ach=ACH, reporting_enabled=True, verified=True) | options


async def publish(p, **options):
    p.user = p.staff
    response = await p.api.put(p.review + "/instructions", json=payload(**options))
    assert response.status_code == 200, response.text
    assert "no-store" in response.headers["cache-control"]
    p.user = p.customer
    result = response.json()
    assert result.pop("customer_reference") == "LOAN-" + p.loan.id.hex[:16].upper()
    return result


async def post(p, form):
    return await p.api.post(
        p.path + "/reports", data=form, files={"proof": ("test.png", image(), "image/png")}
    )


async def test_only_super_admin_can_edit_and_only_granted_loan_receives_details(portal):
    p = portal
    edit = p.review + "/instructions"
    view = p.path + "/instructions"
    for user in [p.customer, p.staff]:
        p.user = user
        if user is p.staff:
            user.role = Role.LOAN_EXEC
        assert (await p.api.get(edit)).status_code == 403
        assert (await p.api.put(edit, json=payload())).status_code == 403
    p.staff.role = Role.SUPER_ADMIN
    result = await publish(p, wire=WIRE.replace("\n", "\r\n"), ach=None)
    assert result["version"] == 1 and result["wire"] == WIRE
    row = await p.db.scalar(select(LoanTransferInstructions.encrypted_content))
    assert row and b"Demo Bank" not in row
    assert await p.db.scalar(select(LoanTransferInstructions.updated_by)) == p.staff.id
    response = await p.api.get(view)
    assert "no-store" in response.headers["cache-control"] and response.json() == result
    summary = await p.api.get(p.path)
    assert summary.json()["wire_available"] and not summary.json()["ach_available"]
    for path in (p.path, "/loan-portal/loans", "/loan-portal/messages"):
        assert "Demo Bank" not in (await p.api.get(path)).text
    assert (await p.api.get(view.replace(str(p.loan.id), str(p.other.id)))).status_code == 404
    p.settings.loan_portal_enabled = False
    assert (await p.api.get(view)).status_code == 404
    p.settings.loan_portal_enabled = True
    p.user = p.staff
    assert (await p.api.get(edit)).json()["wire"] == WIRE
    assert (await p.api.get(view)).status_code == 403
    assert (await p.api.put(edit, json=payload())).status_code == 409
    result = await publish(p, version=1, wire=None)
    assert result["wire"] is None and result["ach"] == ACH
    assert (await p.api.get(view)).json() == result
    await publish(p, version=2, wire=None, ach=None)
    assert "Demo Bank" not in (await p.api.get(view)).text


async def test_validation_and_key_failure_do_not_disclose_directions(portal, monkeypatch):
    p = portal
    p.user = p.staff
    for options in (
        {"verified": False},
        {"wire": WIRE + "\u202e"},
        {"ach": ACH * 300},
        {"extra": "invalid"},
    ):
        response = await p.api.put(p.review + "/instructions", json=payload(**options))
        assert response.status_code == 422 and "Demo Bank" not in response.text
    await publish(p)

    def unavailable(*args, **kwargs):
        raise HTTPException(503, "Private provider error")

    monkeypatch.setattr(secure_ssns, "_file_cipher", unavailable)
    response = await p.api.get(p.path + "/instructions")
    assert response.status_code == 503 and "provider" not in response.text
    p.user = p.staff
    assert (await p.api.put(p.review + "/instructions", json=payload(version=1))).status_code == 503
    assert (await p.db.scalars(select(LoanTransferInstructions.version))).all() == [1]


async def test_pause_withdraw_and_retry_without_double_posting(portal):
    p = portal
    assert (await p.api.get(p.path + "/instructions")).json()["version"] == 0
    assert (await post(p, data(transfer_method="ach"))).status_code == 409
    assert (await post(p, data(transfer_method="plaid_ach"))).status_code == 422
    await publish(p)
    form = data(transfer_method="ach")
    assert (await p.api.post(p.path + "/reports", data=form)).status_code == 422
    report = await send(p, form)
    assert (await post(p, dict(form, transfer_method="wire"))).status_code == 409
    await publish(p, version=1, reporting_enabled=False)
    summary = (await p.api.get(p.path)).json()
    assert not any(
        summary[k] for k in ("can_report", "reporting_enabled", "wire_available", "ach_available")
    )
    assert summary["installments"] and summary["reports"][0]["id"] == report["id"]
    response = (await p.api.get(p.path + "/instructions")).json()
    assert response["wire"] is response["ach"] is None
    assert (await send(p, form))["id"] == report["id"]
    assert (await post(p, data())).status_code == 409
    assert (await post(p, data(transfer_method="ach"))).status_code == 409
    assert len((await p.db.scalars(select(LoanWireReport))).all()) == 1
    await publish(p, version=2, ach=None)
    assert (await post(p, data(transfer_method="ach"))).status_code == 409
    assert (await send(p))["transfer_method"] == "wire"


async def test_customer_initiated_ach_allocates_only_after_review(portal):
    p = portal
    await policy(p)
    await publish(p, wire=None)
    form = data(transfer_method="ach", reference="BANK-ACH-DEMO")
    report = await send(p, form)
    assert report["transfer_method"] == "ach" and report["status"] == "pending"
    assert not (await p.api.get(p.path)).json()["history"]
    assert (await p.api.post(p.path + "/ach")).status_code == 404
    staff = await current(p)
    assert staff["transfer_method"] == "ach"
    path = p.review + "/reports/" + report["id"] + "/review"
    receipt = confirmation(staff)
    response = await p.api.post(path, data=receipt)
    assert response.status_code == 200, response.text
    assert response.json()["status"] == "confirmed"
    assert (await p.api.post(path, data=receipt)).status_code == 200
    assert (await p.db.scalars(select(LoanPortalPayment.source_kind))).all() == ["external_ach"]
    p.user = p.customer
    after = (await p.api.get(p.path)).json()
    assert after["next_due_cents"] == 50000 and len(after["history"]) == 1
    entry = after["history"][0]
    assert entry["method"] == "external_ach" and entry["credited_cents"] == 100000
    for url in [entry["receipt_path"], p.path + "/statement?start=2026-01-01&end=2026-02-01"]:
        raw = (await p.api.get(url)).content
        text = PdfReader(BytesIO(raw)).pages[0].extract_text()
        assert "Bank ACH" in text and "Demo Bank" not in text
