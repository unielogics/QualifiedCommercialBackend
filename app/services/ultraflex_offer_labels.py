"""A short-lived landing receipt links only to the initial QC attribution projection."""

from collections.abc import Mapping
from uuid import UUID, uuid5

from app.config import get_settings
from app.services.pilot_campaign_attribution import safe_ad_metadata, ultraflex_attribution

FIELDS = ("utm_source", "utm_medium", "utm_campaign", "utm_content")
PLACEMENTS = ("facebook", "instagram")
_NAMESPACE = UUID("9eda37e9-f403-4dc4-8429-2c8a50945331")


def visit_key(value: object) -> UUID | None:
    """Keep the browser's one-use random nonce out of the audit and file records."""
    if not isinstance(value, str) or len(value) != 36:
        return None
    try:
        nonce = UUID(value)
    except ValueError:
        return None
    if nonce.version != 4 or str(nonce) != value:
        return None
    return uuid5(_NAMESPACE, value)


def offer_labels(value: object) -> dict[str, str]:
    """Keep each approved creative family and explicit placement distinct."""
    if not isinstance(value, Mapping):
        return {}
    if value.get("utm_campaign") not in (
        "ultraflex_retarget",
        "ultraflex_pmax",
        "ultraflex_search",
    ):
        return {}
    source = value.get("utm_source")
    normalized = {**value, "utm_source": "meta"} if source in PLACEMENTS else value
    labels = ultraflex_attribution(normalized)
    return {**labels, "utm_source": source, **safe_ad_metadata(value, source)} if labels else {}


def initial_campaign(value: object) -> dict[str, str]:
    """Preserve the existing Meta and Google projections for unmodified consumers.

    A malformed receipt can never prevent a start or erase approved labels. A
    receipt is only a candidate until the report matches both time and tuple.
    """
    if not isinstance(value, Mapping):
        return {}
    tags = offer_labels(value)
    # Preserve direct Search metadata. Only the exact four-label website
    # handoff can claim a Search receipt. The ledger verifies time and tuple.
    if tags.get("utm_campaign") == "ultraflex_search" and (
        set(value) != {*FIELDS, "offer_visit_id"}
        or not get_settings().ultraflex_offer_relay_enabled
    ):
        return tags
    if tags.get("utm_source") in PLACEMENTS:
        tags["offer_source"] = tags["utm_source"]
        tags["utm_source"] = "meta"
    key = visit_key(value.get("offer_visit_id"))
    if key and (tags or set(value) == {"offer_visit_id"}):
        tags["offer_visit_ref"] = key.hex
    return tags
