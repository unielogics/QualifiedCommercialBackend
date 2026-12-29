"""Private application reply correlation. No mailbox, webhook, body or send access.

An approved ingress adapter must authenticate the provider and its account before
constructing Delivery from trusted envelope and verification results. Never build
one from a request dict, MIME Authentication-Results or forwarding headers.
The adapter must exclude shared inbox traffic before passing any metadata here.
Correlation is not consent, a login, or permission to disclose application facts.
"""

import hmac
import re
import secrets
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Protocol

from app.services.ultraflex_verification import digest

_PREFIX = "support+qc-app."
_DOMAIN = "@qualifiedcommercial.com"
# The dot separates this from the existing prospect token alphabet.
_ROUTE = re.compile(re.escape(_PREFIX) + r"([0-9a-f]{48})" + re.escape(_DOMAIN))
_REF = re.compile(r"[a-zA-Z0-9:_-]{1,160}")
_ID = re.compile(r"<[A-Za-z0-9._+-]{1,160}@[A-Za-z0-9.-]{1,128}>")
_MAILBOX = re.compile(r"[a-zA-Z0-9_+.-]{1,64}@[a-zA-Z0-9.-]{1,189}")


def new_reply_address() -> str:
    """Put only in Reply-To. Persist the route key, never a plaintext tag or URL."""
    return _PREFIX + secrets.token_hex(24) + _DOMAIN


def route_key(address: str) -> str | None:
    if type(address) is str and (match := _ROUTE.fullmatch(address)):
        return digest("application-mail-route", match[1])
    return None


@dataclass(frozen=True, slots=True, repr=False, kw_only=True)
class Delivery:
    """A single provider-verified message. Unknown evidence never counts as a pass.

    The adapter must check alignment, signed From/To/Message-ID/In-Reply-To,
    and all envelope and visible recipients. It must positively classify direct
    human replies, rejecting resends, lists, bounces, robots and uncertain MIME.
    """

    received_at: datetime
    provider_id: str
    message_id: str
    parent_id: str
    envelope_from: str
    sender: str
    recipient: str
    provider_authenticated: bool = False
    signed_headers_aligned: bool = False
    dmarc_pass: bool = False
    single_sender_and_recipient: bool = False
    forwarded: bool | None = None
    automated: bool | None = None
    attachments: bool | None = None


@dataclass(frozen=True, slots=True, repr=False, kw_only=True)
class Thread:
    """Server-side binding for one verified, authorized application thread."""

    key: str
    verified_sender: str
    outbound_id: str
    sent_at: datetime
    expires_at: datetime
    active: bool = False


class ReplyStore(Protocol):
    """One transaction. No provider payloads or email addresses in the replay ledger."""

    async def lookup(self, key: str) -> tuple[Thread, ...]:
        """Lock up to two matching bindings, including conflicts across workspaces."""
        ...

    async def reserve(self, key: str, provider_key: str, message_key: str) -> bool:
        """Atomically recheck eligibility and consume both globally unique replay keys.

        Return False on either conflict. Commit with downstream work or roll back
        together. Never call a provider as part of reservation.
        """
        ...


def _aware(value: datetime) -> bool:
    return isinstance(value, datetime) and value.utcoffset() is not None


async def reserve_reply(store: ReplyStore, delivery: Delivery, *, now: datetime) -> bool:
    """Accept only a fresh exact reply. No subject, quoted text or References fallback."""
    if type(delivery) is not Delivery:
        return False
    d = delivery
    if (
        d.provider_authenticated is not True
        or d.signed_headers_aligned is not True
        or d.dmarc_pass is not True
        or d.single_sender_and_recipient is not True
        or d.forwarded is not False
        or d.automated is not False
        or d.attachments is not False
        or not _aware(now)
        or not _aware(d.received_at)
        or not now - timedelta(minutes=5) <= d.received_at <= now
    ):
        return False
    for field, pattern in (
        (d.provider_id, _REF),
        (d.message_id, _ID),
        (d.parent_id, _ID),
        (d.sender, _MAILBOX),
        (d.envelope_from, _MAILBOX),
    ):
        if type(field) is not str or not pattern.fullmatch(field):
            return False
    key = route_key(d.recipient)
    if not key or d.sender != d.envelope_from or d.message_id == d.parent_id:
        return False
    matches = await store.lookup(key)
    if len(matches) != 1 or type(matches[0]) is not Thread:
        return False
    thread = matches[0]
    if (
        thread.active is not True
        or type(thread.key) is not str
        or not thread.key.isascii()
        or not hmac.compare_digest(thread.key, key)
        or d.sender != thread.verified_sender
        or d.parent_id != thread.outbound_id
        or not _aware(thread.sent_at)
        or not _aware(thread.expires_at)
        or not thread.sent_at <= d.received_at <= now < thread.expires_at
    ):
        return False
    return (
        await store.reserve(
            key,
            digest("application-mail-provider", d.provider_id),
            digest("application-mail-message", d.message_id),
        )
        is True
    )
