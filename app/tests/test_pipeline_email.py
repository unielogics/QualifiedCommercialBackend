"""Synthetic follow-up fixtures. These tests render locally and never call a provider."""

from urllib.parse import quote, unquote, urlsplit

import pytest
from bs4 import BeautifulSoup

from app.services.messaging.outbox import Draft
from app.services.messaging.redact import mask_all
from app.services.pipeline_email import compose

_STOP = "https://api.qualifiedcommercial.com/api/v1/public/pipeline-follow-up/stop?token=preview"
_KINDS = ("working_capital", "playbook_signup", "playbook_completed")


def sample(**changes):
    values = {
        "kind": "playbook_signup",
        "step": 1,
        "locale": "en",
        "file_label": "Example Design & Fabrication LLC",
        "reference": "QC-I-1234ABCD",
        "whatsapp_url": "https://wa.me/12025550123?text="
        + quote("Hello, my reference is QC-I-1234ABCD"),
        "reply_to": "desk+inquiries@example.test",
        "stop_url": _STOP,
        "address": "100 Example Street, Suite 410, Miami, FL 33101",
        "to_email": "owner@example.test",
    }
    return compose(**{**values, **changes})


@pytest.mark.parametrize("locale", ("en", "es"))
@pytest.mark.parametrize("kind", _KINDS)
def test_complete_sequence_and_accessible_alternatives(locale, kind):
    drafts = [sample(kind=kind, step=step, locale=locale) for step in (1, 2, 3)]
    assert len({draft.subject for draft in drafts}) == 3
    assert len({draft.body_text for draft in drafts}) == 3
    for draft in drafts:
        assert isinstance(draft, Draft)
        assert draft.to == "owner@example.test" and draft.reply_to == "desk+inquiries@example.test"
        assert draft.from_name == "Qualified Commercial"
        assert draft.artifact_locale == locale and not draft.attachments
        assert not draft.cc and not draft.bcc
        assert draft.subject.endswith(" · QC-I-1234ABCD") and "[" not in draft.subject
        assert draft.headers == {
            "List-Unsubscribe": f"<{_STOP}>",
            "List-Unsubscribe-Post": "List-Unsubscribe=One-Click",
        }
        assert draft.secrets == ("preview",)
        assert draft.body_html and len(draft.body_html.encode()) < 20_000
        doc = BeautifulSoup(draft.body_html, "html.parser")
        assert doc.html["lang"] == locale
        assert doc.title.string == draft.subject
        assert doc.find("meta", attrs={"name": "viewport"})
        assert len(doc.find_all("h1")) == 1
        assert not doc.select("script,form,iframe,object,video,link,[background]")
        assert [node["src"] for node in doc.select("[src]")] == [
            f"https://api.qualifiedcommercial.com/api/v1/public/mail-assets/v1/{name}.png"
            for name in ("qc-light", "whatsapp")
        ]
        assert doc.select_one('a[href^="https://wa.me/"] img')["alt"] == ""
        assert all("url(" not in node.get_text().lower() for node in doc.select("style"))
        assert doc.find_all("table") and all(
            t.get("role") == "presentation" for t in doc.find_all("table")
        )
        assert all("url(" not in t["style"].lower() for t in doc.select("[style]"))
        body = doc.body.get_text(" ", strip=True)
        assert ";" not in body and ":" not in body
        for text in (body, draft.body_text):
            assert "QC-I-1234ABCD" in text and "Example Design & Fabrication LLC" in text
            assert "100 Example Street, Suite 410, Miami, FL 33101" in text
            assert "WhatsApp" in text and "owner@example.test" not in text
            assert ("contraseñas" if locale == "es" else "passwords") in text
            assert (
                "Dejar de recibir estos correos"
                if locale == "es"
                else "Stop these follow-up emails"
            ) in text
        for paragraph in doc.body.find_all("p"):
            assert all(part in draft.body_text for part in paragraph.stripped_strings)
        assert doc.h1.string in draft.body_text
        links = doc.body.find_all("a")
        assert all(a.get_text(strip=True) for a in links)
        chat, mail, stop = [a["href"] for a in links]
        assert links[0].parent["bgcolor"] == "#08754d" and "WhatsApp" in links[0].get_text()
        assert "text-decoration:underline" in links[1]["style"]
        assert draft.reply_to in draft.body_text
        reply = urlsplit(mail)
        assert reply.scheme == "mailto" and unquote(reply.path) == draft.reply_to
        assert not reply.query
        assert chat == "https://wa.me/12025550123" and chat in draft.body_text
        assert stop == _STOP and stop in draft.body_text
        redacted, _ = mask_all(draft.body_text, draft.body_html, known=draft.secrets)
        for text in redacted:
            assert "preview" not in text and "/pipeline-follow-up/stop?token=" in text


def test_text_and_attributes_are_escaped_without_losing_accents_or_retaining_prefills():
    label = 'José & María "North" <script>text</script>'
    address = '12 "Example" Plaza\nSuite 2 & 3, <Miami>, FL'
    chat = "https://wa.me/12025550123?text=Hola%20%26%20gracias&app_absent=0"
    draft = sample(file_label=label, address=address, locale="es", whatsapp_url=chat)
    doc = BeautifulSoup(draft.body_html, "html.parser")
    assert not doc.find("script") and not doc.find("miami")
    assert label in doc.body.get_text() and label in draft.body_text
    assert label not in draft.subject and label not in draft.body_html
    assert "Suite 2 & 3, <Miami>" in doc.body.get_text()
    assert "app_absent" not in draft.body_html and "?text=" not in draft.body_text
    assert "https://wa.me/12025550123" in (a["href"] for a in doc.body.find_all("a"))


@pytest.mark.parametrize("locale", ("en", "es"))
@pytest.mark.parametrize("chat", [None, "https://wa.me/12025550147?text=private", "https://wa.me/2025550147/"])
def test_absent_or_retired_contact_falls_back_to_support_without_prefill(locale, chat, monkeypatch):
    from app.services import contact_safety

    monkeypatch.setattr(contact_safety, "_RETIRED_NATIONAL", frozenset({"2025550147"}))
    support = "support@qualifiedcommercial.com"
    draft = sample(locale=locale, whatsapp_url=chat, reply_to=support)
    links = BeautifulSoup(draft.body_html, "html.parser").select("a")
    assert [a["href"] for a in links] == [f"mailto:{support}", _STOP]
    for body in (draft.body_text, draft.body_html):
        assert support in body and _STOP in body
        assert "WhatsApp" not in body and "wa.me" not in body and "0147" not in body
        assert ("por correo" if locale == "es" else "Email support") in body
    assert draft.headers["List-Unsubscribe-Post"] == "List-Unsubscribe=One-Click"


@pytest.mark.parametrize(
    "invalid",
    [
        {"kind": "other"},
        {"locale": "en-US"},
        {"step": 0},
        {"step": 4},
        {"step": True},
        {"reference": "QC-I-1234\r\nBcc: other@example.com"},
        {"reference": "45e2bb17-7bdc-4b9d-b3bf-173dfe079924"},
        {"file_label": "File 45e2bb17-7bdc-4b9d-b3bf-173dfe079924"},
        {"file_label": "See https://other.example"},
        {"file_label": "Name\u202ehidden"},
        {"file_label": "Name\nNew line"},
        {"address": " "},
        {"to_email": "owner@example.test,recipient@example.test"},
        {"to_email": "owner@example.test\nCc: hidden@example.test"},
        {"reply_to": "desk@example.test?bcc=other@example.test"},
        {"reply_to": "Name <desk@example.test>"},
        {"whatsapp_url": "https://wa.me.evil.test/12025550123"},
        {"whatsapp_url": "https://wa.me@evil.test/12025550123"},
        {"whatsapp_url": 'https://wa.me/12025550123" onclick="alert(1)'},
        {"whatsapp_url": "https://wa.me/12025550123?text=hello%0D%0Ainjected"},
        {"whatsapp_url": "javascript:alert(1)"},
        {"whatsapp_url": "https://wa.me/"},
        {"stop_url": _STOP + "\r\nBcc: other@example.test"},
        {"stop_url": _STOP + "&token=second"},
        {"stop_url": _STOP + "#fragment"},
        {"stop_url": "https://user:pass@example.test/stop?token=preview"},
        {"stop_url": "http://example.test/stop?token=preview"},
        {"stop_url": "https://example.test/stop"},
    ],
)
def test_invalid_inputs_fail_before_creating_a_draft(invalid):
    with pytest.raises(ValueError):
        sample(**invalid)
