"""Only QC's own contact output changes. No customer history is rewritten."""

from types import SimpleNamespace

import pytest

from app.routers import application_communications, prequal
from app.services import production_arrangement as pa
from app.services.contact_safety import SUPPORT_EMAIL, is_retired_phone


@pytest.mark.parametrize("value", [
    "8623841951", "+1 (862) 384-1951", "0018623841951", "01118623841951",
    "tel:%2B18623841951;ext=21", "(862) 384.1951 x52", "862-384-1951 ext. 10",
    "https://wa.me/18623841951?text=ref123", "８６２‑３８４‑１９５１",
    "https://api.whatsapp.com/send?phone=%2B18623841951&text=ref123",
])
def test_retired_business_contact_is_identified_by_whole_number(value):
    assert is_retired_phone(value)
    assert pa.is_blank(pa.FIELD_RULES_BY_KEY["rm_phone"], value)


@pytest.mark.parametrize("value", [
    None, "", "1951", "+1 (202) 555-1951", "+1 862 384 1952", "186238419510", "28623841951",
])
def test_unrelated_numbers_are_preserved(value):
    assert not is_retired_phone(value)


def test_firm_signature_cannot_advertise_old_line_or_change_sender_record():
    user = SimpleNamespace(phone="862 384 1951", email="staff@example.test", name="Staff", title="QC")
    assert application_communications._render_footer(
        "{name}\nPhone {phone}\n{email}", user
    ) == "Staff\nstaff@example.test"
    assert application_communications._render_footer(
        "{name}\nWhatsApp https://wa.me/18623841951\nTerms", user
    ) == f"Staff\nWhatsApp {SUPPORT_EMAIL}\nTerms"
    assert application_communications._render_footer(
        "{name} · +1 (862) 384-1951 · Confidential", user
    ) == f"Staff · {SUPPORT_EMAIL} · Confidential"
    signer = prequal._signer_from_account(user, None)
    assert signer.phone is None and signer.email == user.email and signer.name == user.name
    assert user.phone == "862 384 1951"
    user.phone = "+12025551951"
    assert application_communications._render_footer("{phone}", user) == user.phone
    assert not pa.is_blank(pa.FIELD_RULES_BY_KEY["rm_phone"], user.phone)
    assert prequal._signer_from_account(user, None).phone == user.phone
