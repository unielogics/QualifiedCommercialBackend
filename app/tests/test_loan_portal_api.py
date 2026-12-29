"""Real ASGI + local SQLAlchemy sessions. No provider or email traffic."""

# ruff: noqa: F811
from datetime import UTC, date, datetime
from io import BytesIO
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI
from PIL import Image
from pypdf import PdfReader, PdfWriter
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.db import get_db
from app.deps import get_current_user
from app.enums import Role
from app.models.client import Client
from app.models.loan_portal import LoanWireFile, LoanWireReport
from app.models.loan_portal_payments import LoanPortalPayment, ServicingDebitHold
from app.models.payments import ServicingInstallment
from app.models.user import User
from app.models.user_access import UserLoanAccess, UserProductAccess
from app.routers import communications, loan_portal
from app.services import file_events, loan_collection, loan_portal_access, payments
from app.tests.test_loan_collection import db, template  # noqa: F401
from app.tests.test_loan_portal_access import facility

TODAY = date(2026, 2, 1)


def image(fmt="PNG"):
    data = BytesIO()
    Image.new("RGB", (12, 12), "white").save(data, fmt)
    return data.getvalue()


def pdf():
    output = BytesIO()
    writer = PdfWriter()
    writer.add_blank_page(width=300, height=420)
    writer.write(output)
    return output.getvalue()


@pytest.fixture
async def portal(db, monkeypatch):
    settings = SimpleNamespace(loan_portal_enabled=True)
    monkeypatch.setattr(loan_portal_access, "get_settings", lambda: settings)
    monkeypatch.setattr(payments, "_firm_today", lambda: TODAY)
    staff = User(id=uuid4(), email="admin@example.test", name="Review", role=Role.SUPER_ADMIN)
    customer = User(
        id=uuid4(), email="owner@example.test", phone="+12025550123", name="Owner", role=Role.CLIENT
    )
    client = Client(id=uuid4(), name="Test LLC", user_id=customer.id)
    db.add_all([staff, customer, client])
    await db.flush()
    loan, _ = await facility(db, client)
    other, _ = await facility(db, client)
    loan.terms = {
        "amount": "100000",
        "structure": "interest_only",
        "term_months": 3,
        "rate_pct": 9,
        "repayment_frequency": "monthly",
        "payments_per_year": 12,
    }
    loan.closing_reference = "TEST-1"
    loan.first_payment_date = TODAY
    db.add_all(
        [
            UserProductAccess(user_id=customer.id, product="loans"),
            UserLoanAccess(user_id=customer.id, facility_id=loan.id),
        ]
    )
    for n in range(1, 4):
        balloon = 10000000 if n == 3 else 0
        db.add(
            ServicingInstallment(
                id=uuid4(),
                facility_id=loan.id,
                sequence=n,
                due_date=date(2026, n + 1, 1),
                amount_cents=75000 + balloon,
                principal_cents=balloon,
            )
        )
    await db.commit()
    sessions = async_sessionmaker(db.bind, expire_on_commit=False)
    context = SimpleNamespace(
        db=db,
        staff=staff,
        customer=customer,
        user=customer,
        loan=loan,
        other=other,
        settings=settings,
        path=f"/loan-portal/loans/{loan.id}",
        review=f"/loan-portal/staff/{loan.id}",
    )

    async def connection():
        async with sessions.begin() as session:
            yield session

    app = FastAPI()
    app.include_router(loan_portal.router)
    app.include_router(communications.router)
    app.dependency_overrides[get_db] = connection
    app.dependency_overrides[get_current_user] = lambda: context.user
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as api:
        context.api = api
        yield context


def data(**values):
    return {
        "amount_cents": "100000",
        "reference": "WIRE-1",
        "sent_on": str(TODAY),
        "idempotency_key": str(uuid4()),
        **values,
    }


async def send(p, form=None):
    p.user = p.customer
    response = await p.api.post(
        p.path + "/reports",
        data=form or data(),
        files={"proof": ("proof.png", image(), "image/png")},
    )
    assert response.status_code == 200, response.text
    return response.json()


async def policy(p):
    p.user = p.staff
    response = await p.api.put(
        p.review + "/policy",
        json={
            "version": 0,
            "allocation_order": ["fees", "interest", "principal"],
            "overdue_first": True,
            "extra_principal_method": "keep_payment",
            "agreement_reference": "Signed test terms",
        },
    )
    assert response.status_code == 200, response.text
    assert response.json()["version"] == 1


async def current(p):
    p.user = p.staff
    response = await p.api.get(p.review)
    assert response.status_code == 200, response.text
    return response.json()["reports"][0]


def confirmation(report, **overrides):
    return {
        "action": "confirm",
        "version": report["version"],
        "received_on": str(TODAY),
        "received_cents": "100000",
        "bank_reference": "BANK-123",
        "idempotency_key": str(uuid4()),
        **overrides,
    }


async def test_pending_wire_confirmation_and_evidence_isolation(portal):
    p = portal
    await policy(p)
    p.user = p.customer
    assert (await p.api.get("/loan-portal/loans")).json()["items"][0]["business_name"] == "Test LLC"
    assert (await p.api.get(f"/loan-portal/loans/{p.other.id}")).status_code == 404
    assert (await p.api.post(p.path + "/ach")).status_code == 404
    preview = await p.api.post(p.path + "/preview", json={"amount_cents": 100000})
    assert preview.json()["next_due_cents"] == 50000
    form = data()
    report = await send(p, form)
    assert report["id"] == (await send(p, form))["id"]
    assert report["status"] == "pending"
    before = (await p.api.get(p.path)).json()
    assert before["next_due_cents"] == 75000 and not before["history"]
    assert await p.db.scalar(select(func.count()).select_from(ServicingDebitHold)) == 2
    assert (await p.api.get(report["proof_path"])).content == image()
    assert (
        await p.api.get(report["proof_path"].replace(str(p.loan.id), str(p.other.id)))
    ).status_code == 404
    assert (await p.api.get(p.review)).status_code == 403
    staff = await current(p)
    assert (await p.api.get("/loan-portal/staff")).json()["items"][0]["pending_count"] == 1
    assert (await p.api.get(staff["proof_path"])).content == image()
    path = p.review + "/reports/" + report["id"]
    receipt = confirmation(staff)
    response = await p.api.post(path + "/review", data=receipt)
    assert response.status_code == 200, response.text
    assert response.json()["status"] == "confirmed"
    assert (await p.api.post(path + "/review", data=receipt)).status_code == 200
    assert (await p.api.post(path + "/review", data=confirmation(staff))).status_code == 409
    attached = await p.api.post(
        path + "/attachment", files={"staff_pdf": ("admin.pdf", pdf(), "application/pdf")}
    )
    assert attached.status_code == 200, attached.text
    assert await p.db.scalar(select(func.count()).select_from(LoanPortalPayment)) == 1
    assert (
        await p.db.scalar(
            select(func.count())
            .select_from(ServicingDebitHold)
            .where(ServicingDebitHold.status == "active")
        )
        == 0
    )
    p.user = p.customer
    assert (await p.api.get(attached.json()["staff_pdf_path"])).status_code == 403
    after = (await p.api.get(p.path)).json()
    assert after["outstanding_principal_cents"] == 10000000
    assert after["next_due_cents"] == 50000
    assert "staff_pdf_path" not in after["reports"][0] and len(after["history"]) == 1
    for url in (
        after["history"][0]["receipt_path"],
        after["documents"][0]["download_path"],
        p.path + "/statement?start=2026-01-01&end=2026-02-01",
    ):
        doc = await p.api.get(url)
        assert doc.status_code == 200 and PdfReader(BytesIO(doc.content)).pages
    p.settings.loan_portal_enabled = False
    assert (await p.api.get(report["proof_path"])).status_code == 404
    assert (await current(p))["status"] == "confirmed"


async def test_invalid_files_never_create_reports_or_holds(portal):
    p = portal
    for files in (
        None,
        {"proof": ("fake.pdf", b"%PDF-1.3 broken%%EOF", "application/pdf")},
        {"proof": ("fake.png", b"wrong", "image/png")},
        {"proof": ("fake.png", image("JPEG"), "image/png")},
    ):
        response = await p.api.post(p.path + "/reports", data=data(), files=files)
        assert response.status_code == 422, response.text
    for model in (LoanWireReport, LoanWireFile, ServicingDebitHold, LoanPortalPayment):
        assert await p.db.scalar(select(func.count()).select_from(model)) == 0
    response = await p.api.post(
        p.path + "/reports", data=data(), files={"proof": ("proof.pdf", pdf(), "application/pdf")}
    )
    assert response.status_code == 200, response.text


async def test_unapplied_then_allocate_and_reverse(portal, monkeypatch):
    from app.services import loan_portal_allocation

    p = portal
    report = await send(p)
    path = p.review + "/reports/" + report["id"] + "/review"
    staff = await current(p)
    response = await p.api.post(path, data=confirmation(staff))
    assert response.json()["status"] == "unapplied"
    await policy(p)
    assert (await p.api.post(path, data=confirmation(staff))).status_code == 409
    response = await p.api.post(path, data=confirmation(await current(p)))
    assert response.json()["status"] == "confirmed", response.text
    reverse = confirmation(response.json(), action="reverse", note="Bank return")
    # March 3 in UTC, March 2 on the servicing calendar.
    monkeypatch.setattr(
        loan_portal_allocation,
        "datetime",
        SimpleNamespace(now=lambda tz: datetime(2026, 3, 3, 1, tzinfo=UTC)),
    )
    response = await p.api.post(path, data=reverse)
    assert response.status_code == 200, response.text
    assert response.json()["status"] == "reversed"
    monkeypatch.setattr(payments, "_firm_today", lambda: date(2026, 3, 2))
    p.user = p.customer
    account = (await p.api.get(p.path)).json()
    assert account["next_due_cents"] == 75000
    assert account["history"][0]["status"] == "reversed"
    assert account["history"][0]["reversed_on"] == "2026-03-02"
    statement = await p.api.get(p.path + "/statement?start=2026-03-01&end=2026-03-02")
    activity = PdfReader(BytesIO(statement.content)).pages[0].extract_text()
    assert "Reversal" in activity and "-$1,000.00" in activity
    receipt = await p.api.get(account["history"][0]["receipt_path"])
    assert "2026-03-02" in PdfReader(BytesIO(receipt.content)).pages[0].extract_text()


async def test_portal_support_omits_retired_configuration_and_keeps_valid_phone(portal, monkeypatch):
    from app.config import Settings
    from app.services import contact_safety

    assert Settings.model_fields["loan_portal_support_phone"].default == "+18623841951"
    monkeypatch.setattr(contact_safety, "_RETIRED_NATIONAL", frozenset({"2025550147"}))
    settings = SimpleNamespace(loan_portal_support_phone="", loan_portal_support_email=" ")
    monkeypatch.setattr(loan_portal.records, "get_settings", lambda: settings)
    for number in ("", "+12025550147", "1 (202) 555-0147", "tel:%2B12025550147"):
        settings.loan_portal_support_phone = number
        response = await portal.api.get(portal.path)
        assert response.status_code == 200
        assert response.json()["support"] == {
            "phone": None, "email": "support@qualifiedcommercial.com", "unread_count": 0,
        }
    settings.loan_portal_support_phone = "+18623841951"
    settings.loan_portal_support_email = "desk@example.com"
    support = (await portal.api.get(portal.path)).json()["support"]
    assert support["phone"] == "+18623841951" and support["email"] == "desk@example.com"


async def test_support_and_preference_boundaries(portal, monkeypatch):
    from app.models.notification import Notification

    p = portal

    async def skip_events(*args, **kwargs):
        return None

    monkeypatch.setattr(file_events, "emit", skip_events)
    prefs = await p.api.put(p.path + "/preferences", json={"email": False, "sms": False})
    assert prefs.json() == {"email": False, "sms": False}
    assert await loan_collection._portal_opt_out(p.db, p.loan.id, "email", p.customer.email)
    assert await loan_collection._portal_opt_out(p.db, p.loan.id, "sms", p.customer.phone)
    assert not await loan_collection._portal_opt_out(p.db, p.other.id, "sms", p.customer.phone)
    response = await p.api.post(p.path + "/messages", json={"body": "Can you check the transfer?"})
    assert response.json()["items"][0]["mine"]
    p.user = p.staff
    inbox = await p.api.get("/communications/threads?source_kind=servicing")
    assert inbox.status_code == 200, inbox.text
    (thread,) = inbox.json()["items"]
    assert thread["unread_count"] == 1 and thread["assigned_desk"] == "Unassigned"
    path = "/communications/threads/" + thread["id"]
    seen = await p.api.post(
        path + "/seen", json={"message_ids": [response.json()["items"][0]["id"]]}
    )
    assert seen.status_code == 200
    assert (await p.api.get(path)).json()["thread"]["unread_count"] == 0
    reply = await p.api.post(path + "/messages", json={"body": "We are reviewing it."})
    assert reply.status_code == 200, reply.text
    p.user = p.customer
    assert (await p.api.get(p.path)).json()["support"]["unread_count"] == 1
    notification = await p.db.scalar(
        select(Notification).where(Notification.recipient_user_id == p.customer.id)
    )
    assert notification.deep_link == f"/messages?loan={p.loan.id}"
    assert notification.channels == ["in_app"]
    assert (await p.api.get("/loan-portal/messages")).json()["items"][0]["unread_count"] == 1
    rows = (await p.api.get(p.path + "/messages")).json()["items"]
    assert rows[-1]["body"] == "We are reviewing it."
    assert rows[0]["sent_at"] < rows[-1]["sent_at"]
    await p.api.post(p.path + "/messages/seen", json={"message_ids": [rows[-1]["id"]]})
    assert (await p.api.get("/loan-portal/messages")).json()["items"][0]["unread_count"] == 0
    p.user = p.staff
    p.settings.loan_portal_enabled = False
    assert (await p.api.get(path)).json()["thread"]["can_reply"] is False


async def test_duplicate_bank_credit_and_pending_review_exceptions(portal):
    p = portal
    await policy(p)
    first = await send(p)
    second = await send(p)
    p.user = p.staff

    async def decide(which, action, **changes):
        queue = (await p.api.get(p.review)).json()["reports"]
        report = next(r for r in queue if r["id"] == which["id"])
        return await p.api.post(
            p.review + "/reports/" + report["id"] + "/review",
            data=confirmation(report, action=action, **changes),
        )

    async def active():
        return await p.db.scalar(
            select(func.count())
            .select_from(ServicingDebitHold)
            .where(ServicingDebitHold.status == "active")
        )

    assert (await decide(first, "confirm", received_cents="99999")).status_code == 422
    assert (
        await decide(first, "request_info", note="Please verify this transfer in Messages.")
    ).json()["status"] == "needs_info"
    assert await active() == 4
    assert (await decide(second, "confirm")).json()["status"] == "confirmed"
    assert await active() == 2
    assert (await decide(first, "confirm", bank_reference=" bank-123 ")).status_code == 409
    assert await active() == 2
    assert (await decide(first, "duplicate", note="Already recorded.")).json()[
        "status"
    ] == "duplicate"
    assert await active() == 0
    assert await p.db.scalar(select(func.count()).select_from(LoanPortalPayment)) == 1
    assert (await p.api.get("/loan-portal/staff")).json()["items"] == []


async def test_denied_report_does_not_credit_or_cancel_other_reports(portal):
    p = portal
    await policy(p)
    form = data(amount_cents="25000")
    report = await send(p, form)
    changed = await p.api.post(
        p.path + "/reports",
        data={**form, "reference": "different"},
        files={"proof": ("proof.png", image(), "image/png")},
    )
    assert changed.status_code == 409
    staff = await current(p)
    p.settings.loan_portal_enabled = False
    url = p.review + "/reports/" + report["id"] + "/review"
    rejected = await p.api.post(
        url, data=confirmation(staff, action="reject", note="Transfer not received.")
    )
    assert rejected.json()["status"] == "declined"
    assert await p.db.scalar(select(func.count()).select_from(LoanPortalPayment)) == 0
    assert (await p.db.scalar(select(ServicingDebitHold))).status == "resolved"


@pytest.mark.parametrize("fmt,extension", [("JPEG", "jpg"), ("PNG", "png"), ("WEBP", "webp")])
def test_supported_image_formats_are_verified_from_bytes(fmt, extension):
    from app.services.loan_portal_wires import validate_file

    file = validate_file(image(fmt), "proof." + extension)
    assert file["media_type"] == "image/" + fmt.lower() and len(file["sha256"]) == 64
