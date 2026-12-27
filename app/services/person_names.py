"""Conservative exclusions for personal-name fields. Never infer identity from contact data."""

from __future__ import annotations

import re
import unicodedata

_PLACEHOLDERS = frozenset("""
ultraflex ultraflexapplicant applicant borrower owner businessowner business customer client signer
guarantor test testing dummy placeholder unknown none null notprovided notavailable
firstname lastname fullname yourname name solicitante prestatario propietario representante
desconocido prueba nombre apellido sinnombre sinapellido asdf asdfgh asdfghjkl qwerty
qwertyuiop abc xyz loremipsum testuser firstnamelastname
""".split())
_GENERIC_WORDS = _PLACEHOLDERS | frozenset("""
sample loan application contact user company representative primary secondary authorized co first middle last
your legal new main street small funding commercial qualified capital term ez ultra flex missing pending
del de la el prestamo solicitud negocio empresa principal credito aval cliente sin datos
""".split())
_ORGANIZATION = re.compile(r"(?:^|[\s,])(?:llc|inc|corp|ltd|llp)\.?$", re.IGNORECASE)
_DIGITS_OR_URL = re.compile(r"@|://|www\.|\d", re.IGNORECASE)


def is_person_name(value: str | None) -> bool:
    """Reject clear non-names without a dictionary of acceptable names or alphabets."""
    if not value or not isinstance(value, str):
        return False
    text = unicodedata.normalize("NFKC", value).strip()
    if _DIGITS_OR_URL.search(text) or _ORGANIZATION.search(text) or re.fullmatch(r"n\s*/\s*a", text, re.I):
        return False
    folded = "".join(
        char for char in unicodedata.normalize("NFKD", text.lower())
        if not unicodedata.combining(char)
    )
    words = re.findall(r"[^\W\d_]+", folded)
    key = "".join(words)
    if any(word in {"ultraflex", "applicant", "solicitante"} for word in words):
        return False
    if not key or key in _PLACEHOLDERS or re.fullmatch(r"([a-z])\1{2,}", key):
        return False
    return len(words) < 2 or not all(word in _GENERIC_WORDS for word in words)


def is_person_name_pair(first: str | None, last: str | None) -> bool:
    return is_person_name(first) and is_person_name(last) and is_person_name(f"{first} {last}")


def owner_has_person_name(owner) -> bool:
    return is_person_name_pair(getattr(owner, "first_name", None), getattr(owner, "last_name", None))


def displayed_owner_names(owner) -> tuple[str, str]:
    return displayed_person_names(owner.first_name, owner.last_name)


def displayed_person_names(first: str | None, last: str | None) -> tuple[str, str]:
    """Show legacy invalid parts as missing, leaving the persisted row and history intact."""
    if is_person_name_pair(first, last):
        return first, last
    valid_first, valid_last = is_person_name(first), is_person_name(last)
    if valid_first and valid_last:
        return "", ""
    return first if valid_first else "", last if valid_last else ""
