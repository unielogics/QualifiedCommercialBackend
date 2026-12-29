"""Contact values retired by QC. Never use a suffix alone to identify a phone."""

import re
import unicodedata
from urllib.parse import parse_qs, unquote, urlsplit

SUPPORT_EMAIL = "support@qualifiedcommercial.com"
_RETIRED_NATIONAL = "8623841951"
_SEPARATOR = r"[\s().+\-‐‑‒–—]*"
_RETIRED_CONTACT = re.compile(
    r"(?<!\d)(?:(?:00|011)?1" + _SEPARATOR + r")?"
    + _SEPARATOR.join(_RETIRED_NATIONAL)
    + r"(?!\d)"
)


def contains_retired_contact(text: str) -> bool:
    """For QC contact fields and signature templates only, never applicant content."""
    normalized = unicodedata.normalize("NFKC", unquote(text))
    return bool(_RETIRED_CONTACT.search(normalized))


def is_retired_phone(value: object) -> bool:
    """Recognize the former QC number even in legacy NANP and URI formats."""
    if not isinstance(value, str) or not value.strip():
        return False
    text = unicodedata.normalize("NFKC", unquote(value)).casefold()
    text = re.split(r"(?:;|[?#]|\bext(?:ension)?\.?|(?<=\d)\s*x)\s*", text, maxsplit=1)[0]
    digits = re.sub(r"[^0-9]", "", text)
    return digits in {prefix + _RETIRED_NATIONAL for prefix in ("", "1", "001", "0111")} or contains_retired_contact(value)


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


# Apply only to authored QC contact copy, before recipient values are merged.
# Consume an entire obsolete chat link so none of its prefilled text travels.
_CONTACT = re.compile(
    r"""(?P<link>(?:(?:https?|whatsapp)://|(?:www\.)?wa\.me/|(?:(?:api|web|www)\.)?whatsapp\.com/)[^\s<>"']+)"""
    r"""|(?<!\w)(?:(?:tel|sms):)?(?:\+?(?:001|0111|1)[ .‐‑‒–—-]*)?"""
    r"""\(?[0-9]{3}\)?[ .‐‑‒–—-]*[0-9]{3}[ .‐‑‒–—-]*[0-9]{4}(?!\w)""", re.I,
)


def support_copy(text: str) -> str:
    def replacement(match):
        value = match[0]
        retired = is_retired_chat(value) if match["link"] else is_retired_phone(value)
        return SUPPORT_EMAIL if retired else value

    return _CONTACT.sub(replacement, text)
