"""Firm addresses for newly issued communications and documents only."""

import re

QC_STREET = "275 Huyler St"
QC_CITY = "Hackensack, NJ 07606"
QC_ADDRESS = f"{QC_STREET}, {QC_CITY}"

# A signed agreement might have relied on defaults rather than stored fields.
# Keep those defaults for historical rendering. Never migrate recipient addresses.
LEGACY_QC_STREET = "14 53rd St #408N"
LEGACY_QC_CITY = "Brooklyn, NY 11232"
LEGACY_QC_ADDRESS = f"{LEGACY_QC_STREET}, {LEGACY_QC_CITY}"
_RETIRED = re.compile(
    r"(?<!\w)14\s+53rd\s+St(?:reet)?\.?[\s,]+(?:#|(?:Suite|Ste|Unit)\.?)?\s*408\s*N"
    r"[\s,]+Brooklyn[\s,]+(?:NY|New\s+York)\s+11232(?![\w-])",
    re.IGNORECASE,
)


def is_retired_qc_address(value: str) -> bool:
    return bool(_RETIRED.fullmatch(value.strip()))


def has_retired_qc_footer(body: str) -> bool:
    """Check QC's own line even if HTML or plain text wraps the address."""
    return any(
        _RETIRED.match(body, prefix.end())
        for prefix in re.finditer(r"Qualified\s+Commercial\s*·\s*", body, re.IGNORECASE)
    )


def current_qc_footer(template: str) -> str:
    """Use only for QC's configured firm signature, never free-form messages."""
    return _RETIRED.sub(QC_ADDRESS, template)
