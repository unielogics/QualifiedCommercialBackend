"""First-party, fixed-label attribution for the Dec. 2026 QC campaign pilot.

URL tags are a reported source hint, never identity, consent, evidence of an ad
click or underwriting input. No browser identifiers or financial data belong here.
"""
from collections.abc import Mapping
from typing import Any

_UTM_KEYS = ("utm_source", "utm_medium", "utm_campaign", "utm_content")
# Only labels assigned by QC to this pilot enter these reports. Add a new label
# deliberately when setting up a different creative, not from arbitrary URL text.
_CONTENT = {
    "underwriting_secrets": frozenset({"earnings_gap", "tax_filing"}),
    "ultraflex_retarget": frozenset({"video_a", "image_b"}),
}


def safe_pilot_tags(value: object, *, campaign: str) -> dict[str, str]:
    """Require the entire known label tuple; drop malformed/unknown input."""
    if not isinstance(value, Mapping) or campaign not in _CONTENT:
        return {}
    tags = {key: value.get(key) for key in _UTM_KEYS}
    if not all(isinstance(v, str) and 0 < len(v) <= 64 for v in tags.values()):
        return {}
    if (tags["utm_source"], tags["utm_medium"], tags["utm_campaign"]) != (
        "meta", "paid_social", campaign,
    ):
        return {}
    if tags["utm_content"] not in _CONTENT[campaign]:
        return {}
    return tags


def ultraflex_attribution(value: object) -> dict[str, str]:
    return safe_pilot_tags(value, campaign="ultraflex_retarget")


def intake_pilot_tags(state: object) -> dict[str, str]:
    """Project only known tags from the existing immutable signup attribution."""
    if not isinstance(state, dict):
        return {}
    attribution = state.get("signup_attribution")
    # Blueprint stays on the same canonical intake when staff changes its type.
    if isinstance(state.get("blueprint"), dict):
        return safe_pilot_tags(attribution, campaign="underwriting_secrets")
    if state.get("experience_mode") == "ultraflex_staged":
        return ultraflex_attribution(attribution)
    if state.get("source") == "small_business_loans" and state.get("small_business_request_hash"):
        return ultraflex_attribution(attribution)
    return {}


def intake_milestones(state: object, tags: Mapping[str, Any]) -> dict[str, int]:
    """Each intake contributes once at each verified first-party milestone."""
    if not tags or not isinstance(state, dict):
        return {}
    if tags["utm_campaign"] == "underwriting_secrets":
        blueprint = state["blueprint"]
        return {
            "playbook_signups": 1,
            "playbook_converted": int(bool(blueprint.get("converted_at"))),
            # Conversion alone is not submission: use the client application service's marker.
            "application_submissions": int(bool(blueprint.get("converted_at") and state.get("client_application_submitted_at"))),
        }
    stage = state.get("ultraflex_application")
    staged = state.get("experience_mode") == "ultraflex_staged"
    result = {
        "application_starts": int(staged),
        "application_submissions": int(
            bool(stage.get("submitted_at")) if staged and isinstance(stage, dict)
            else bool(state.get("small_business_request_hash")) if not staged else False
        ),
    }
    # Legacy review creates its intake only after receipt; it cannot prove
    # pre-submission starts. Only staged draft creation counts as a start.
    return result
