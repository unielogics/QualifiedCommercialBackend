"""Only QC's own contact output changes. No customer history is rewritten."""

from types import SimpleNamespace

import pytest

from app.routers import application_communications, prequal
from app.services import contact_safety
from app.services import production_arrangement as pa
from app.services.contact_safety import SUPPORT_EMAIL, is_retired_phone


@pytest.mark.parametrize("value", [
    "8623841951", "+1 (862) 384-1951", "0018623841951", "01118623841951",
    "tel:%2B18623841951;ext=21", "(862) 384.1951 x52", "862-384-1951 ext. 10",
    "https://wa.me/18623841951?text=ref123", "８６２‑３８４‑１９５１",
    "https://api.whatsapp.com/send?phone=%2B18623841951&text=ref123",
])
def test_qc_support_number_is_current(value):
    assert not is_retired_phone(value)
    assert not contact_safety.contains_retired_contact(value)


@pytest.mark.parametrize("value", [
    "2025550147", "+1 (202) 555-0147", "0012025550147", "01112025550147",
    "tel:%2B12025550147;ext=21", "(202) 555.0147 x52", "202-555-0147 ext. 10",
    "https://wa.me/12025550147?text=ref123", "２０２‑５５５‑０１４７",
    "https://api.whatsapp.com/send?phone=%2B12025550147&text=ref123",
])
def test_retired_business_contact_is_identified_by_whole_number(monkeypatch, value):
    monkeypatch.setattr(contact_safety, "_RETIRED_NATIONAL", frozenset({"2025550147"}))
    assert is_retired_phone(value)
    assert pa.is_blank(pa.FIELD_RULES_BY_KEY["rm_phone"], value)


@pytest.mark.parametrize("value", [
    None, "", "0147", "+1 (303) 555-0147", "+1 202 555 0148", "120255501470", "22025550147",
])
def test_unrelated_numbers_are_preserved(monkeypatch, value):
    monkeypatch.setattr(contact_safety, "_RETIRED_NATIONAL", frozenset({"2025550147"}))
    assert not is_retired_phone(value)


def test_firm_signature_cannot_advertise_old_line_or_change_sender_record(monkeypatch):
    monkeypatch.setattr(contact_safety, "_RETIRED_NATIONAL", frozenset({"2025550147"}))
    user = SimpleNamespace(phone="202 555 0147", email="staff@example.test", name="Staff", title="QC")
    assert application_communications._render_footer(
        "{name}\nPhone {phone}\n{email}", user
    ) == "Staff\nstaff@example.test"
    assert application_communications._render_footer(
        "{name}\nWhatsApp https://wa.me/12025550147\nTerms", user
    ) == f"Staff\nWhatsApp {SUPPORT_EMAIL}\nTerms"
    assert application_communications._render_footer(
        "{name} · +1 (202) 555-0147 · Confidential", user
    ) == f"Staff · {SUPPORT_EMAIL} · Confidential"
    signer = prequal._signer_from_account(user, None)
    assert signer.phone is None and signer.email == user.email and signer.name == user.name
    assert user.phone == "202 555 0147"
    user.phone = "+18623841951"
    assert application_communications._render_footer("{phone}", user) == user.phone
    assert not pa.is_blank(pa.FIELD_RULES_BY_KEY["rm_phone"], user.phone)
    assert prequal._signer_from_account(user, None).phone == user.phone
