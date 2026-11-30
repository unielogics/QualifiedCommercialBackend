"""Keep the house number (and unit) a person typed when a lookup only knows the street.

Address lookups do not know every building. Asked for "12 Sample Street", a
provider that has the street but not number 12 answers with the street alone:
"Sample Street, Tampa, FL 33602". Picking that suggestion used to replace what
the person typed with the provider's answer, so the number they entered was
gone from the form, from the file and from every document made from it, and
nobody was told.

The rule here is narrow on purpose. A typed number is put back only when

* the lookup's answer is a street with no house number of its own (a building
  or a named place keeps exactly what the provider says),
* what was typed after the number names that same street, and
* the number is not simply the ZIP code typed first.

A unit ("Apt 4B", "Suite 200", "#3") is carried the same way when the answer
has none. Nothing is ever invented: every digit that is added was typed.
"""

from __future__ import annotations

import re
from typing import Any

#: "12", "12A", "100-12" (Queens), "12 1/2", then the rest of what was typed.
_LEADING_NUMBER = re.compile(r"^\s*(\d{1,6}(?:-\d{1,5})?[A-Za-z]?(?:\s\d/\d)?)[\s,]+(\S.*)$")
#: "Apt 4B", "Suite 200", "unit 7", "Apt B", "#3". The value is a number (with
#: an optional letter) or one letter, so "Unity Street" is not a unit.
_UNIT_VALUE = r"(?:[A-Za-z]?\d{1,5}[A-Za-z]?|[A-Za-z])"
_UNIT = re.compile(
    rf"(?:^|[\s,])((?:apt|apartment|unit|suite|ste)\b\.?\s*#?\s*{_UNIT_VALUE}|#\s?{_UNIT_VALUE})(?=[\s,.]|$)",
    re.IGNORECASE,
)

_SHORT = {
    "n": "north", "s": "south", "e": "east", "w": "west",
    "ne": "northeast", "nw": "northwest", "se": "southeast", "sw": "southwest",
    "st": "street", "str": "street", "ave": "avenue", "av": "avenue", "rd": "road", "dr": "drive",
    "blvd": "boulevard", "ln": "lane", "ct": "court", "pl": "place", "ter": "terrace", "terr": "terrace",
    "pkwy": "parkway", "cir": "circle", "hwy": "highway", "sq": "square", "trl": "trail",
    "tpke": "turnpike", "expy": "expressway", "aly": "alley", "plz": "plaza",
}
#: Words that say what kind of street or which side of town, not which street.
_GENERIC = frozenset(_SHORT.values()) | {"way", "the", "row", "walk", "path", "loop", "run"}


def leading_house_number(text: Any) -> tuple[str, str] | None:
    """("12", "Sample Street Tampa") from what was typed, or None.

    An ordinal street name ("5th Avenue", "22nd Street") is not a house number.
    """
    match = _LEADING_NUMBER.match(str(text or ""))
    if match is None:
        return None
    return match.group(1), match.group(2).strip()


def _words(text: Any) -> list[str]:
    tokens = re.sub(r"[^a-z0-9]+", " ", str(text or "").lower()).split()
    return [_SHORT.get(token, token) for token in tokens]


def names_same_street(typed: Any, street: Any) -> bool:
    """Whether what was typed after the number names this street.

    Compared on the words that identify a street ("Durand" in "S Durand Pl"),
    so an abbreviation, a missing "Place" or a name still being typed all
    match, and a different street does not.
    """
    typed_words, street_words = _words(typed), _words(street)
    if not typed_words or not street_words:
        return False
    names = [word for word in street_words if word not in _GENERIC] or street_words
    heard = [word for word in typed_words if word not in _GENERIC] or typed_words
    return any(
        said == name or (len(said) >= 3 and name.startswith(said)) or (len(name) >= 3 and said.startswith(name))
        for name in names
        for said in heard
    )


def typed_unit(text: Any) -> str | None:
    """"Apt 4B" from "12 Sample Street Apt 4B, Tampa", or None."""
    match = _UNIT.search(str(text or ""))
    if match is None:
        return None
    return " ".join(match.group(1).split())


def number_for_street(typed: Any, street: Any, *, zip_code: Any = None) -> str | None:
    """The typed house number, when it belongs to this street."""
    found = leading_house_number(typed)
    if found is None or not str(street or "").strip():
        return None
    number, rest = found
    if zip_code and number == str(zip_code).strip()[:5]:
        return None  # a ZIP code typed first
    return number if names_same_street(rest, street) else None


def with_number(text: Any, number: str, street: Any) -> str:
    """One line of address text with the typed number in front of its street."""
    line = str(text or "").strip()
    if not line:
        return f"{number} {str(street).strip()}"
    first = line.split(",", 1)[0]
    if leading_house_number(first) is None and names_same_street(first, street):
        return f"{number} {line}"
    return line


def keep_typed(parts: Any, typed: Any, *, street_name: Any, has_number: bool) -> bool:
    """Put the typed house number and unit back on a resolved address.

    ``parts`` is the lookup's answer (street, line2, city, state, zip, full)
    and is changed in place. ``street_name`` is the bare street the provider
    matched; ``has_number`` says the provider already gave a house number, in
    which case the number is theirs and stays as it is. True when anything was added.
    """
    changed = False
    street = str(street_name or "").strip()
    if not has_number and street:
        number = number_for_street(typed, street, zip_code=getattr(parts, "zip", None))
        if number:
            current = str(getattr(parts, "street", None) or "").strip() or street
            parts.street = current if leading_house_number(current) else f"{number} {current}"
            if getattr(parts, "full", None):
                parts.full = with_number(parts.full, number, street)
            changed = True
    unit = typed_unit(typed)
    if unit and not str(getattr(parts, "line2", None) or "").strip() and (changed or has_number):
        full = str(getattr(parts, "full", None) or "")
        if unit.lower() not in full.lower() and unit.lower() not in str(parts.street or "").lower():
            parts.line2 = unit
            if full:
                head, comma, tail = full.partition(",")
                parts.full = f"{head.strip()} {unit}{comma}{tail}"
            changed = True
    return changed
