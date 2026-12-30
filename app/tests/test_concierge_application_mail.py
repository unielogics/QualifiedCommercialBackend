"""Fictional application mail metadata. No provider, database, inbox, or delivery."""

import asyncio
import re
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest

from app.services.concierge import application_mail as mail

NOW = datetime(2026, 1, 10, 14, 30, tzinfo=UTC)
ADDRESS = "support+qc-app." + "a" * 48 + "@qualifiedcommercial.com"
SENDER = "applicant@example.test"
REPLY = mail.Delivery(
    received_at=NOW - timedelta(seconds=15),
    provider_id="synthetic-01",
    message_id="<reply1@example.test>",
    parent_id="<sent1@example.test>",
    envelope_from=SENDER,
    sender=SENDER,
    recipient=ADDRESS,
    provider_authenticated=True,
    signed_headers_aligned=True,
    dmarc_pass=True,
    single_sender_and_recipient=True,
    forwarded=False,
    automated=False,
    attachments=False,
)


class FakeStore:
    def __init__(self):
        self.rows = (
            mail.Thread(
                key=mail.route_key(ADDRESS),
                verified_sender=SENDER,
                outbound_id=REPLY.parent_id,
                sent_at=NOW - timedelta(hours=1),
                expires_at=NOW + timedelta(hours=1),
                active=True,
            ),
        )
        self.lookups = 0
        self.seen = set()

    async def lookup(self, key):
        self.lookups += 1
        await asyncio.sleep(0)
        return self.rows

    async def reserve(self, key, provider_key, message_key):
        assert all(re.fullmatch("[a-f0-9]{64}", k) for k in (key, provider_key, message_key))
        if self.seen.intersection({provider_key, message_key}):
            return False
        self.seen.update((provider_key, message_key))
        return True


@pytest.fixture
def store(monkeypatch):
    monkeypatch.setattr("app.services.ultraflex_verification._secret", lambda: b"fictional")
    return FakeStore()


async def test_private_route_and_opaque_replay_keys(store, caplog):
    first, second = mail.new_reply_address(), mail.new_reply_address()
    assert mail.route_key(first) and mail.route_key(first) != mail.route_key(second)
    assert len(first.split("@")[0]) <= 64
    assert "." in first.split("+")[1].split("@")[0]  # not a prospect token
    assert await mail.reserve_reply(store, REPLY, now=NOW) is True
    for sensitive in (SENDER, ADDRESS, REPLY.provider_id, REPLY.message_id, REPLY.parent_id):
        assert sensitive not in repr((REPLY, store.rows, store.seen)) + caplog.text


@pytest.mark.parametrize(
    "change",
    [
        {"provider_authenticated": False},
        {"provider_authenticated": "true"},
        {"signed_headers_aligned": False},
        {"dmarc_pass": None},
        {"single_sender_and_recipient": False},
        {"automated": True},
        {"automated": None},
        {"forwarded": True},
        {"forwarded": None},
        {"attachments": True},
        {"attachments": None},
        {"received_at": NOW - timedelta(minutes=5, microseconds=1)},
        {"received_at": NOW + timedelta(seconds=1)},
        {"received_at": NOW.replace(tzinfo=None)},
        {"envelope_from": "other@example.test"},
        {"sender": "applicant@example.test\r\nBcc: x@example.test"},
        {"recipient": "support@qualifiedcommercial.com"},
        {"recipient": "support+prospect0123456789@qualifiedcommercial.com"},
        {"recipient": ADDRESS + ".invalid"},
        {"recipient": ADDRESS + ", bcc@example.test"},
        {"recipient": ADDRESS + "\r\n"},
        {"recipient": None},
        {"message_id": REPLY.parent_id},
        {"provider_id": ""},
        {"parent_id": ""},
        {"parent_id": REPLY.parent_id + " <sent2@example.test>"},
    ],
)
async def test_untrusted_metadata_never_looks_up_a_thread(store, change):
    assert not await mail.reserve_reply(store, replace(REPLY, **change), now=NOW)
    assert store.lookups == 0 and not store.seen


async def test_untrusted_headers_or_missing_proof_are_not_delivery(store):
    raw = {"Authentication-Results": "dmarc=pass", "provider_authenticated": True}
    assert not await mail.reserve_reply(store, raw, now=NOW)
    assert not await mail.reserve_reply(store, REPLY, now=NOW.replace(tzinfo=None))
    assert store.lookups == 0


@pytest.mark.parametrize(
    "change",
    [
        {"key": "b" * 64},
        {"verified_sender": "someone@example.test"},
        {"verified_sender": "Applicant@example.test"},
        {"outbound_id": "<other@example.test>"},
        {"sent_at": NOW},
        {"expires_at": NOW},
        {"active": False},
    ],
)
async def test_exact_active_binding_required(store, change):
    store.rows = (replace(store.rows[0], **change),)
    assert not await mail.reserve_reply(store, REPLY, now=NOW)
    assert not store.seen


async def test_no_guessing_or_fallback(store):
    store.rows *= 2
    assert not await mail.reserve_reply(store, REPLY, now=NOW)
    store.rows = ()
    assert not await mail.reserve_reply(store, REPLY, now=NOW)
    assert not store.seen


async def test_duplicate_delivery_and_new_provider_reference(store):
    results = await asyncio.gather(*(mail.reserve_reply(store, REPLY, now=NOW) for _ in range(5)))
    assert results.count(True) == 1
    other = replace(REPLY, provider_id="synthetic-02")
    assert not await mail.reserve_reply(store, other, now=NOW)
    duplicate = replace(REPLY, message_id="<reply2@example.test>")
    assert not await mail.reserve_reply(store, duplicate, now=NOW)
    assert await mail.reserve_reply(store, replace(other, message_id=duplicate.message_id), now=NOW)
