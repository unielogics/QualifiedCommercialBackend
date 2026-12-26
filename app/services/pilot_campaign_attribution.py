"""First-party, fixed-label attribution for the Dec. 2026 QC campaign pilot.

URL tags are a reported source hint, never identity, consent, evidence of an ad
click or underwriting input. No browser identifiers or financial data belong here.
"""

from collections.abc import Mapping
from typing import Any

_UTM_KEYS = ("utm_source", "utm_medium", "utm_campaign", "utm_content")
# Only labels assigned by QC to this pilot enter these reports. Add a new label
# deliberately when setting up a different creative, not from arbitrary URL text.
GOOGLE_PMAX = ("google", "cpc", "ultraflex_pmax", "asset_en")
GOOGLE_SEARCH = ("google", "cpc", "ultraflex_search", "core_en")
_CAMPAIGNS = {
    "underwriting_secrets": (
        ("meta", "paid_social", "underwriting_secrets", "earnings_gap"),
        ("meta", "paid_social", "underwriting_secrets", "tax_filing"),
    ),
    "ultraflex_retarget": (
        ("meta", "paid_social", "ultraflex_retarget", "video_a"),
        ("meta", "paid_social", "ultraflex_retarget", "image_b"),
    ),
    "ultraflex_pmax": (GOOGLE_PMAX,),
    "ultraflex_search": (GOOGLE_SEARCH,),
}


def google_search_labels() -> dict[str, str]:
    """Reconstruct only QC's existing four Search labels for a validated guide handoff."""
    return dict(zip(_UTM_KEYS, GOOGLE_SEARCH, strict=True))


def safe_pilot_tags(value: object, *, campaign: str) -> dict[str, str]:
    """Require the entire known label tuple; drop malformed/unknown input."""
    if not isinstance(value, Mapping) or campaign not in _CAMPAIGNS:
        return {}
    labels = tuple(value.get(key) for key in _UTM_KEYS)
    if not all(isinstance(v, str) for v in labels) or labels not in _CAMPAIGNS[campaign]:
        return {}
    return dict(zip(_UTM_KEYS, labels, strict=True))


def ultraflex_attribution(value: object) -> dict[str, str]:
    if not isinstance(value, Mapping):
        return {}
    campaign = value.get("utm_campaign")
    if campaign not in ("ultraflex_retarget", "ultraflex_pmax", "ultraflex_search"):
        return {}
    if campaign == "ultraflex_search" and any(
        isinstance(key, str) and key not in _UTM_KEYS and key.strip().lower() in _UTM_KEYS
        for key in value
    ):
        return {}
    return safe_pilot_tags(value, campaign=campaign)


def google_pmax_file(state):
    return _google_file(state, GOOGLE_PMAX)


def google_search_file(state):
    return _google_file(state, GOOGLE_SEARCH)


def _google_file(state, expected):
    """Match the stored four labels within exactly one UltraFlex cohort."""
    from sqlalchemy import and_, func, or_

    tags = state["signup_attribution"]
    return and_(
        ~func.coalesce(state["blueprint"].as_string().like("{%"), False),
        or_(
            state["experience_mode"].as_string() == "ultraflex_staged",
            and_(
                state["source"].as_string() == "small_business_loans",
                state["small_business_request_hash"].as_string() != "",
            ),
        ),
        *(
            tags[key].as_string() == label
            for key, label in zip(_UTM_KEYS, expected, strict=True)
        ),
    )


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
            "application_submissions": int(
                bool(blueprint.get("converted_at") and state.get("client_application_submitted_at"))
            ),
        }
    stage = state.get("ultraflex_application")
    staged = state.get("experience_mode") == "ultraflex_staged"
    result = {
        "application_starts": int(staged),
        "application_submissions": int(
            bool(stage.get("submitted_at"))
            if staged and isinstance(stage, dict)
            else bool(state.get("small_business_request_hash"))
            if not staged
            else False
        ),
    }
    # Legacy review creates its intake only after receipt; it cannot prove
    # pre-submission starts. Only staged draft creation counts as a start.
    return result
