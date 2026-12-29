"""First-party, fixed-label attribution for the Dec. 2026 QC campaign pilot.

URL tags are a reported source hint, never identity, consent, evidence of an ad
click or underwriting input. No browser identifiers or financial data belong here.
"""

import json
import re
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any

from app.program_display import ULTRAFLEX_PROGRAM_KEY

_UTM_KEYS = ("utm_source", "utm_medium", "utm_campaign", "utm_content")
_META_KEYS = ("campaign_id", "adset_id", "ad_id", "site_source")
_GOOGLE_KEYS = ("campaign_id", "ad_group_id", "ad_id")
AD_KEYS = frozenset((*_META_KEYS, *_GOOGLE_KEYS))
_PLACEMENTS = {"fb": "facebook", "ig": "instagram"}
_ID = re.compile(r"[1-9][0-9]{0,19}")
# Only explicit provenance on the canonical intake. An assigned agent, a public
# form URL or absence of paid tags tells us nothing about the acquisition source.
_RECORDED = {
    # "partner" can also be stamped by a foreclosure email lookup or a
    # subsequent promotion. Only dealer_partner identifies the creating actor.
    "dealer_partner": "referral",
    "referral": "referral",
    "direct": "direct",
    "organic": "organic",
}
# Only labels assigned by QC to this pilot enter these reports. Add a new label
# deliberately when setting up a different creative, not from arbitrary URL text.
GOOGLE_PMAX = ("google", "cpc", "ultraflex_pmax", "asset_en")
GOOGLE_SEARCH = ("google", "cpc", "ultraflex_search", "core_en")
GOOGLE_SEARCH_ES = ("google", "cpc", "ultraflex_search", "core_es")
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
    "ultraflex_search": (GOOGLE_SEARCH, GOOGLE_SEARCH_ES),
    "ultraflex_es": (
        ("facebook", "paid_social", "ultraflex_es", "image_a"),
        ("instagram", "paid_social", "ultraflex_es", "image_a"),
    ),
}


def google_search_labels(content: str = "core_en") -> dict[str, str]:
    """The original Search label is independent of the current form language."""
    for labels in _CAMPAIGNS["ultraflex_search"]:
        if labels[-1] == content:
            return dict(zip(_UTM_KEYS, labels, strict=True))
    return {}


def safe_ad_metadata(value: object, source: str) -> dict[str, str]:
    """Filter optional fields independently. Never accept general URL parameters."""
    if not isinstance(value, Mapping) or source not in ("meta", "facebook", "instagram", "google"):
        return {}
    fields = _GOOGLE_KEYS if source == "google" else _META_KEYS
    aliases = {k.strip().lower() for k in value if isinstance(k, str) and k not in fields}
    result = {}
    for key in fields:
        item = value.get(key)
        if not isinstance(item, str) or key in aliases:
            continue
        if key == "site_source":
            if source == "meta" and item in _PLACEMENTS:
                result[key] = item
        elif _ID.fullmatch(item):
            result[key] = item
    return result


def file_campaign(tags: Mapping[str, str]) -> dict[str, Any]:
    """Separate the new fields from the existing four-label report projection.

    Called only during intake creation with the already-validated campaign.
    No profile lookup by email or late enrichment on an existing file.
    """
    keep = (*_UTM_KEYS, "offer_source", "offer_visit_ref")
    initial = {key: tags[key] for key in keep if key in tags}
    metadata = safe_ad_metadata(tags, tags.get("offer_source") or tags.get("utm_source", ""))
    if metadata:
        initial["ad_metadata"] = metadata
    return initial


def safe_pilot_tags(value: object, *, campaign: str) -> dict[str, str]:
    """Require the entire known label tuple; drop malformed/unknown input."""
    if not isinstance(value, Mapping) or campaign not in _CAMPAIGNS:
        return {}
    if any(
        isinstance(key, str) and key not in _UTM_KEYS and key.strip().lower() in _UTM_KEYS
        for key in value
    ):
        return {}
    labels = tuple(value.get(key) for key in _UTM_KEYS)
    if not all(isinstance(v, str) for v in labels) or labels not in _CAMPAIGNS[campaign]:
        return {}
    return dict(zip(_UTM_KEYS, labels, strict=True))


def ultraflex_attribution(value: object) -> dict[str, str]:
    if not isinstance(value, Mapping):
        return {}
    campaign = value.get("utm_campaign")
    if campaign not in ("ultraflex_retarget", "ultraflex_pmax", "ultraflex_search", "ultraflex_es"):
        return {}
    return safe_pilot_tags(value, campaign=campaign)


def google_pmax_file(state):
    return _google_file(state, GOOGLE_PMAX)


def google_search_file(state, content: str | None = None):
    from sqlalchemy import false, or_

    return or_(false(), *(
        _google_file(state, labels) for labels in _CAMPAIGNS["ultraflex_search"]
        if content is None or labels[-1] == content
    ))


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


def intake_acquisition(intake) -> dict[str, Any]:
    """Read only the first file's provenance, for authorized staff views.

    The earliest provable timestamp is the server's intake creation time. This
    is not the time of an ad impression, click or subsequent application.
    """
    state = getattr(intake, "intake_state", None)
    state = state if isinstance(state, dict) else {}
    labels = intake_pilot_tags(state)
    program = state.get("requested_funding_program")
    if isinstance(state.get("blueprint"), dict):
        funnel = "playbook"
    elif state.get("experience_mode") == "ultraflex_staged" or (
        state.get("source") == "small_business_loans" and (
            labels or (isinstance(program, dict) and program.get("program_key") == ULTRAFLEX_PROGRAM_KEY)
        )
    ):
        funnel = "ultraflex"
    else:
        funnel = "unknown"
    stamp = getattr(intake, "created_at", None)
    acquired_at = None
    if isinstance(stamp, datetime):
        acquired_at = stamp.replace(tzinfo=stamp.tzinfo or UTC).astimezone(UTC).isoformat()
    result = {"funnel": funnel, "acquired_at": acquired_at}
    if not labels:
        source = _RECORDED.get(getattr(intake, "source_kind", None), "unknown")
        return {**result, "source": source, "evidence": "recorded" if source != "unknown" else "unknown"}

    stored = state["signup_attribution"]
    metadata = safe_ad_metadata(stored.get("ad_metadata"), labels["utm_source"])
    if labels["utm_campaign"] == "ultraflex_es":
        source = labels["utm_source"]
    elif labels["utm_source"] == "meta":
        offer = stored.get("offer_source") if funnel == "ultraflex" else None
        placement = _PLACEMENTS.get(metadata.pop("site_source", None))
        if offer in _PLACEMENTS.values() and placement and placement != offer:
            source = "meta"
        else:
            source = offer if offer in _PLACEMENTS.values() else placement or "meta"
    else:
        source = "google_search" if labels["utm_campaign"] == "ultraflex_search" else "google_pmax"
    return {
        **result,
        "source": source,
        "evidence": "url_tagged",
        "utm_campaign": labels["utm_campaign"],
        "utm_content": labels["utm_content"],
        **metadata,
    }


def acquisition_filter(intake, *, source: str | None = None, ad_id: str | None = None):
    """Filter an already permission-scoped query before pagination.

    The expressions below use the same first-file gates as intake_pilot_tags.
    A JSON string comparison for the ad ID keeps numbers and leading zeroes
    from matching string IDs on either SQLite or PostgreSQL.
    """
    from sqlalchemy import String, and_, case, cast, false, func, or_, true

    if source is None and ad_id is None:
        return true()
    if ad_id is not None and (not isinstance(ad_id, str) or not _ID.fullmatch(ad_id)):
        return false()
    state = intake.intake_state
    tags = state["signup_attribution"]
    metadata = tags["ad_metadata"]
    blueprint = func.coalesce(cast(state["blueprint"], String).like("{%"), False)
    ultraflex = and_(
        ~blueprint,
        or_(
            state["experience_mode"].as_string() == "ultraflex_staged",
            and_(
                state["source"].as_string() == "small_business_loans",
                state["small_business_request_hash"].as_string() != "",
            ),
        ),
    )

    def cohort(campaign):
        return or_(*(
            and_(*(tags[k].as_string() == v for k, v in zip(_UTM_KEYS, labels, strict=True)))
            for labels in _CAMPAIGNS[campaign]
        ))

    meta = or_(
        and_(blueprint, cohort("underwriting_secrets")),
        and_(ultraflex, cohort("ultraflex_retarget")),
    )
    search = and_(ultraflex, cohort("ultraflex_search"))
    spanish_meta = and_(ultraflex, cohort("ultraflex_es"))
    pmax = and_(ultraflex, cohort("ultraflex_pmax"))
    conditions = []
    if ad_id is not None:
        conditions.extend([
            or_(meta, spanish_meta, search, pmax),
            cast(metadata["ad_id"], String) == json.dumps(ad_id),
        ])
    if source is not None:
        offer = case((ultraflex, tags["offer_source"].as_string()))
        reported = metadata["site_source"].as_string()
        placement = case(
            *(
                (or_(offer == name, reported == code), name)
                for code, name in _PLACEMENTS.items()
            ),
            else_="meta",
        )
        conflict = or_(
            and_(offer == "facebook", reported == "ig"),
            and_(offer == "instagram", reported == "fb"),
        )
        resolved = case(
            (meta, case((conflict, "meta"), else_=placement)),
            (spanish_meta, tags["utm_source"].as_string()),
            (search, "google_search"),
            (pmax, "google_pmax"),
            else_=case(_RECORDED, value=intake.source_kind, else_="unknown"),
        )
        conditions.append(resolved == source)
    return and_(*conditions)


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
