"""Provider boundary checks with synthetic data only. No live API calls."""

import base64
from email import policy
from email.parser import BytesParser
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest
from bs4 import BeautifulSoup
from fastapi import FastAPI

from app.private_api_cache import PrivateApiCacheMiddleware
from app.routers import mail_assets
from app.services.email import design, gmail_client, ses_client, social_footer, user_inbox_sync
from app.services.messaging import redact

SUBJECT = "Your document checklist"
TEXT = (
    "Hi <Taylor> & Co.\n\nWhen: Tuesday\nDuration: 30 minutes\n\n"
    "Open your room: https://app.qualifiedcommercial.com/view?id=123&token=sensitive123\n\n"
    "A <<script> is text."
)
EMAIL = "owner@example.test"


@pytest.mark.parametrize("route", ["gmail", "simple", "raw"])
def test_direct_plain_senders_always_get_two_parts_and_consistent_branding(monkeypatch, route):
    if route == "gmail":
        message = gmail_client.build_message(
            to=EMAIL,
            from_email="staff@example.test",
            subject=SUBJECT,
            body=TEXT,
        )
        wire = base64.urlsafe_b64decode(message.raw_base64)
    else:
        client = Mock()
        monkeypatch.setattr(
            ses_client,
            "get_settings",
            lambda: SimpleNamespace(
                ses_region="us-east-1",
                ses_from_address="staff@example.test",
                ses_configuration_set="",
            ),
        )
        monkeypatch.setattr(ses_client, "_ses_client", lambda *a, **k: client)
        if route == "raw":
            assert ses_client.send_raw_email(to_emails=[EMAIL], subject=SUBJECT, body_text=TEXT).ok
            wire = client.send_raw_email.call_args.kwargs["RawMessage"]["Data"]
        else:
            assert ses_client.send_email(to_email=EMAIL, subject=SUBJECT, body_text=TEXT).ok
            parts = client.send_email.call_args.kwargs["Message"]["Body"]
            html = parts["Html"]["Data"]
            text = parts["Text"]["Data"]
    if route != "simple":
        msg = BytesParser(policy=policy.default).parsebytes(wire)
        assert msg.get_content_type() == "multipart/alternative"
        text = msg.get_body(preferencelist=("plain",)).get_content().rstrip("\n")
        html = msg.get_body(preferencelist=("html",)).get_content().rstrip("\n")
    assert text.startswith(TEXT)
    assert social_footer.prepare(text, html, subject=SUBJECT) == (text, html)
    doc = BeautifulSoup(html, "html.parser")
    assert len(doc.select("html[data-qc-mail]")) == 1 and len(doc.select("body")) == 1
    assert doc.h1.string == SUBJECT and not doc.select("script,svg,iframe,form,object")
    assert "Hi <Taylor> & Co." in doc.get_text()
    assert doc.find("a", string="Open your room")["href"].endswith("id=123&token=sensitive123")
    assert doc.select_one("img")["src"] == design.ASSETS + "/qc-light.png"
    for name, url in (("Instagram", design.INSTAGRAM_URL), ("Facebook", design.FACEBOOK_URL)):
        links = doc.find_all("a", href=url)
        assert len(links) == 1 and links[0].img["alt"] == name
        assert links[0].img["src"] == design.ASSETS + "/" + name.lower() + ".png"
        assert url not in doc.get_text() and text.count(url) == 1
    for img in doc.select("img"):
        assert "?" not in img["src"] and img.get("width") and img.get("height")
    masked, _ = redact.mask_all(text, html)
    assert all("sensitive123" not in copy for copy in masked)


def test_promote_known_links_only_preserve_quotes_and_special_characters():
    text = "Review: https://app.qualifiedcommercial.com.example.test/path\n\nhttps://qualifiedcommercial.com@untrusted.test/fake"
    _, html = social_footer.prepare(text, None, subject="A & B <b>hello</b>", social=False)
    doc = BeautifulSoup(html, "html.parser")
    assert doc.h1.string == "A & B <b>hello</b>" and not doc.select("a")
    for line in text.split("\n\n"):
        assert line in doc.get_text()


def test_rich_alert_actions_use_first_party_destinations_and_preserve_entities():
    rich = (
        "<p>New request</p><ul><li><strong>Name:</strong> A &amp; B</li></ul>"
        '<p><a href="https://app.qualifiedcommercial.com/files?id=23&amp;tab=all">View file</a></p>'
        '<p><a href="https://app.qualifiedcommercial.com/clients">View client</a></p>'
    )
    _, html = social_footer.prepare("New request", rich, subject="Assigned file")
    doc = BeautifulSoup(html, "html.parser")
    assert (
        doc.find("td", string="A & B")
        and doc.find("a", string="View file").parent["bgcolor"] == "#00685f"
    )
    assert doc.find("a", string="View file")["href"].endswith("?id=23&tab=all")
    assert "underline" in doc.find("a", string="View client")["style"]
    _, html = social_footer.prepare(
        "Open: https://app.qualifiedcommercial.com/files",
        "<p>Open: https://app.qualifiedcommercial.com/files</p>",
        subject="Your file",
    )
    assert (
        BeautifulSoup(html, "html.parser").find("a", string="Open")["href"]
        == "https://app.qualifiedcommercial.com/files"
    )


def test_link_free_summary_stays_link_free_through_final_transport():
    html = design.render("File summary", "<p>New event</p>", social=False)
    text, sent = social_footer.prepare("New event", html, subject="File summary")
    assert text == "New event" and sent == html and "href=" not in sent


def test_very_long_stylesheet_in_custom_template_does_not_duplicate_the_layout():
    html = design.render(
        "Sample",
        "<h2>News</h2>",
        title=None,
        styles="<style>" + " .hero{color:navy}" * 150 + "</style>",
    )
    text, prepared = social_footer.prepare("News", html, subject="Sample")
    assert prepared == html and text.count("Instagram:") == 1
    assert social_footer.prepare(text, prepared, subject="Sample") == (text, prepared)


def test_code_is_readable_without_images_and_masked_in_history():
    text, html = social_footer.prepare(
        "Your code is 524389. It expires in 15 minutes.", None, subject="Verification code"
    )
    assert "524389" in text and "524389" in html and "instagram" not in html and "wa.me" not in html
    safe, hits = redact.mask_all(text, html)
    assert all("524389" not in part for part in safe) and "formatted_code" in hits
    assert BeautifulSoup(html, "html.parser").select_one("strong").get_text() == "524389"


async def test_only_the_fixed_public_png_set_is_cacheable():
    api = FastAPI()
    api.include_router(mail_assets.router, prefix="/api/v1")
    api.add_middleware(PrivateApiCacheMiddleware)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=api), base_url="https://api.qualifiedcommercial.com"
    ) as client:
        for name in mail_assets.NAMES:
            src = f"{design.ASSETS}/{name}.png"
            result = await client.get(src)
            assert result.status_code == 200 and result.headers["content-type"] == "image/png"
            assert (
                "immutable" in result.headers["cache-control"]
                and "set-cookie" not in result.headers
            )
            assert result.content.startswith(b"\x89PNG\r\n") and len(result.content) < 40_000
            assert (await client.head(src)).status_code == 200
        for invalid in ("missing.png", "NOTICE.txt", "qc.png.png", "qc.svg", "private.png"):
            result = await client.get(design.ASSETS + "/" + invalid)
            assert result.status_code == 404 and "no-store" in result.headers["cache-control"]


def test_large_html_history_and_old_kms_rows_round_trip(monkeypatch):
    from app.services import provider_secrets

    monkeypatch.setattr(
        user_inbox_sync, "get_settings", lambda: SimpleNamespace(provider_secrets_kms_key_id="test")
    )

    def encode(value):
        assert len(value.encode()) <= 4096
        return base64.b64encode(value.encode()).decode()

    monkeypatch.setattr(provider_secrets, "_encrypt_kms", encode)
    monkeypatch.setattr(
        provider_secrets, "_decrypt_kms", lambda value: base64.b64decode(value).decode()
    )
    for original in (
        "Text",
        "é" * 2048,
        "á" * 2049,
        design.render("Sample", design.paragraph("Hello there") * 20),
    ):
        encrypted, provider = user_inbox_sync._encrypt_body(original)
        assert provider == "aws_kms" and encrypted != original
        assert encrypted.startswith("mail-v1:") == (len(original.encode()) > 4096)
        assert user_inbox_sync.decrypt_body(encrypted, provider) == original
