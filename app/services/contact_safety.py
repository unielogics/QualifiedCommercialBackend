"""QC support details. A published phone number grants no outreach permission."""

import re
import unicodedata
from urllib.parse import parse_qs, unquote, urlsplit

SUPPORT_EMAIL = "support@qualifiedcommercial.com"
SUPPORT_PHONE = "+18623841951"
_RETIRED_NATIONAL: frozenset[str] = frozenset()
_SEPARATOR = r"[\s().+\-‐‑‒–—]*"


def contains_retired_contact(text: str) -> bool:
    """For QC contact fields and signature templates only, never applicant content."""
    if not _RETIRED_NATIONAL:
        return False
    normalized = unicodedata.normalize("NFKC", unquote(text))
    return any(
        re.search(
            r"(?<!\d)(?:(?:00|011)?1" + _SEPARATOR + r")?"
            + _SEPARATOR.join(number) + r"(?!\d)", normalized,
        )
        for number in _RETIRED_NATIONAL
    )


def is_retired_phone(value: object) -> bool:
    """Match only explicitly retired numbers, including legacy NANP and URI formats."""
    if not _RETIRED_NATIONAL or not isinstance(value, str) or not value.strip():
        return False
    text = unicodedata.normalize("NFKC", unquote(value)).casefold()
    text = re.split(r"(?:;|[?#]|\bext(?:ension)?\.?|(?<=\d)\s*x)\s*", text, maxsplit=1)[0]
    digits = re.sub(r"[^0-9]", "", text)
    return any(
        digits == prefix + number
        for number in _RETIRED_NATIONAL for prefix in ("", "1", "001", "0111")
    ) or contains_retired_contact(value)


def is_retired_chat(value: str) -> bool:
    try:
        parts = urlsplit(value if "://" in value else f"//{value}")
        host = (parts.hostname or "").rstrip(".")
    except ValueError:
        return False
    if host in {"wa.me", "www.wa.me", "whatsapp.com", "www.whatsapp.com",
                "api.whatsapp.com", "web.whatsapp.com"} or parts.scheme == "whatsapp":
        return is_retired_phone(parts.path) or any(
            is_retired_phone(number) for key, values in parse_qs(parts.query).items()
            if key.casefold() == "phone" for number in values
        )
    return False


def needs_chat_fallback(value: str) -> bool:
    """A contact may be current while its old chat links contain private prefills."""
    try:
        parts = urlsplit(value if "://" in value else f"//{value}")
        host = (parts.hostname or "").rstrip(".")
    except ValueError:
        return True
    if parts.scheme == "whatsapp" or host in {
        "wa.me", "www.wa.me", "whatsapp.com", "www.whatsapp.com",
        "api.whatsapp.com", "web.whatsapp.com",
    }:
        return not re.fullmatch(r"(?:https://)?wa\.me/[1-9][0-9]{6,14}/?", value, re.I) or is_retired_chat(value)
    return False


# Apply only to authored QC contact copy, before recipient values are merged.
# Consume the entire unsafe chat link so none of its prefilled text travels.
_CONTACT = re.compile(
    r"""(?P<link>(?:(?:https?|whatsapp)://|(?:www\.)?wa\.me/|(?:(?:api|web|www)\.)?whatsapp\.com/)[^\s<>"']+)"""
    r"""|(?<!\w)(?:(?:tel|sms):)?(?:\+?(?:001|0111|1)[ .‐‑‒–—-]*)?"""
    r"""\(?[0-9]{3}\)?[ .‐‑‒–—-]*[0-9]{3}[ .‐‑‒–—-]*[0-9]{4}(?!\w)""", re.I,
)


def support_copy(text: str) -> str:
    def replacement(match):
        value = match[0]
        fallback = needs_chat_fallback(value) if match["link"] else is_retired_phone(value)
        return SUPPORT_EMAIL if fallback else value

    return _CONTACT.sub(replacement, text)
