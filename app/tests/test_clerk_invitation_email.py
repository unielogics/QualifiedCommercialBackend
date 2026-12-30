"""Invitation presentation must never be inferred from the user's role alone."""

from html.parser import HTMLParser
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from app.enums import Role
from app.services import clerk
from app.services.email import design
from app.services.email.clerk_invitation import invitation_template


@pytest.mark.parametrize(
    "role, products, active, live, loan",
    [
        (Role.CLIENT, ["loans"], True, True, True),
        (Role.CLIENT, ["loans", "funding"], True, True, True),
        (Role.DEALER, ["audit", "loans"], True, True, True),
        (Role.DEALER, ["audit"], True, True, False),
        (Role.CLIENT, ["funding"], True, True, False),
        (Role.FIELD_REP, ["funding", "audit", "field_desk"], True, True, False),
        (Role.CAPITAL_PARTNER, None, True, True, False),
        (Role.CLIENT, ["loans"], False, True, False),
        (Role.CLIENT, ["loans"], True, False, False),
    ],
)
async def test_clerk_invitation_metadata(monkeypatch, role, products, active, live, loan):
    settings = SimpleNamespace(clerk_secret_key="fake", loan_portal_enabled=live)
    monkeypatch.setattr(clerk, "get_settings", lambda: settings)
    post = AsyncMock(return_value=httpx.Response(200, json={"id": "invitation_test"}))
    monkeypatch.setattr(httpx.AsyncClient, "post", post)
    url = "https://example.test/sign-in"
    await clerk.invite_user(
        "test@example.test",
        "Test",
        role,
        redirect_url=url,
        account_types=products,
        account_status="active" if active else "suspended",
    )
    post.assert_awaited_once()
    invitation = post.await_args.kwargs["json"]
    metadata = invitation["public_metadata"]
    assert metadata.get("loan_portal_invite", False) is loan
    assert invitation["redirect_url"] == url
    if products is not None:
        assert metadata["account_types"] == sorted(products)
    assert "notify" not in invitation


class Assets(HTMLParser):
    def __init__(self):
        super().__init__()
        self.links = []
        self.images = []

    def handle_starttag(self, tag, attrs):
        if tag == "a":
            self.links.append(dict(attrs)["href"])
        if tag == "img":
            self.images.append(dict(attrs)["src"])


def test_branding_and_ticket_are_shared_but_payment_instructions_are_conditional():
    import re

    source = invitation_template()
    assert source["body"].count("{{#if ") == source["body"].count("{{/if}}") == 4
    condition = r"{{#if invitation\.public_metadata\.loan_portal_invite}}(.*?){{else}}(.*?){{/if}}"
    for loan in (True, False):
        result = {
            k: re.sub(condition, r"\1" if loan else r"\2", v, flags=re.S) for k, v in source.items()
        }
        body = result["body"]
        assert "{{#if" not in body
        assert ("manage your loan" in result["subject"]) is loan
        for label in [
            "Track your payments",
            "Report a bank transfer",
            "available wire or ACH instructions",
            "PDF or photo",
            "Message our team",
        ]:
            assert (label in body) is loan
        assets = Assets()
        assets.feed(body)
        assert assets.links.count("{{action_url}}") == 2
        assert "{{invitation.expires_in_days}}" in body
        assert design.INSTAGRAM_URL in assets.links
        assert design.FACEBOOK_URL in assets.links
        assert "mailto:support@qualifiedcommercial.com" in assets.links
        for icon in ("qc-light", "instagram", "facebook"):
            assert assets.images.count(f"{design.ASSETS}/{icon}.png") == 1
