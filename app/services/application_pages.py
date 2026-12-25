"""Public form paths for the staff pipeline. Never return a query, token or arbitrary URL."""

import re
from urllib.parse import urlsplit

from app.services.intake_source import safe_source_url

WORKING_PAGE = "/programs/quidity-working-capital"
_FORMS = {
    "working": {WORKING_PAGE},
    "ultraflex": {"/ultraflex"},
    "rescue": {"/foreclosure-bailout"},
    "loan": {
        "/ultraflex",
        "/small-business-loans/compare",
        "/small-business-loans/ez-term-loan",
        "/small-business-loans/secured-mca-refinancing",
        "/small-business-loans/jumbo-term-loan",
    },
    "business": {"/tax-and-funding-readiness"}
    | {
        "/financing/" + slug
        for slug in (
            "business-capital",
            "business-line-of-credit",
            "interest-only-line-of-credit",
            "flexible-payment-line-of-credit",
            "interest-only-business-loan",
            "plumbing-business",
            "electrical-contractor",
            "hvac-business",
            "mca-refinance",
            "industries",
            "compare",
        )
    },
}
_PAGES = set.union(*_FORMS.values()) | {
    "/",
    "/working-capital-loans",
    "/audit",
    "/online-credit-card-processing",
    "/academy",
    "/capital-readiness",
    "/equipment-financing",
    "/business-funding-check",
    "/small-business-loans",
    "/programs",
    "/micro-loan",
    "/mca-refinance",
    "/grocery-store-financing",
    "/capital-partners",
    "/emergency-business-funding",
    "/explore",
    "/ez-term-loan",
    "/sba",
    "/sba/auto",
    "/merchant-processing",
    "/manufacturing-business-loans",
    "/merchant-processing/apply",
    "/funding-playbook",
    "/revenue-based-financing",
    "/revenue-based-financing-vs-merchant-cash-advance",
    "/start",
    "/partners",
    "/support",
    "/merchant-cash-advance-consolidation",
    "/partners/professionals",
    "/partners/professionals/tax-season-2027",
    "/medical-practice-financing",
    "/merchant-cash-advance",
    "/mca-refinance-calculator",
    "/lenders/apply",
    "/partners/benefits",
    "/partners/professionals/apply",
}


def _base(path: str) -> str:
    if path == "/es":
        return "/"
    return path[3:] if path.startswith("/es/") else path


def form_attribution(flow: str, source_path: str | None, *, fallback: str | None = None) -> dict:
    if source_path and _base(source_path) in _FORMS[flow]:
        return {"page": source_path}
    if fallback:
        return {"page": fallback, "page_inferred": True}
    return {}


def public_path(value: object) -> str | None:
    url = safe_source_url(value, relative=True)
    if not url:
        return None
    parsed = urlsplit(url)
    if parsed.hostname not in {"qualifiedcommercial.com", "www.qualifiedcommercial.com"}:
        return None
    path = parsed.path.rstrip("/") or "/"
    base = _base(path)
    if base in _PAGES or re.fullmatch(
        r"/(?:programs|academy|academy/category)/[a-z][a-z0-9-]{1,119}", base
    ):
        return path
    return None


def page_fields(intake) -> dict:
    state = getattr(intake, "intake_state", None) or {}
    raw = state.get("signup_attribution") if isinstance(state, dict) else None
    tags = raw if isinstance(raw, dict) else {}
    page = public_path(tags.get("page"))
    inferred = bool(tags.get("page_inferred")) or bool(
        page and _base(page) == "/small-business-loans"
    )
    if not page or inferred:
        entry = public_path(tags.get("entry_url"))
        if entry and entry != "/":
            page, inferred = entry, False
    if not page and isinstance(state, dict):
        prefix = "/es" if getattr(intake, "preferred_language", None) == "es" else ""
        if getattr(intake, "referral_source", None) == "capital_blueprint":
            blueprint = state.get("blueprint")
            answers = blueprint.get("answers") if isinstance(blueprint, dict) else None
            page = prefix + (
                "/funding-playbook"
                if isinstance(answers, dict) and answers.get("public_flow_version") == 2
                else "/business-funding-check"
            )
        elif state.get("experience_mode") == "ultraflex_staged":
            page = prefix + "/ultraflex"
        elif getattr(intake, "source_kind", None) == "public_form":
            if getattr(intake, "variant", None) == "commercial_foreclosure_bailout_v1":
                page = prefix + "/foreclosure-bailout"
            elif getattr(intake, "variant", None) == "mca_refi_v1":
                page = prefix + "/mca-refinance"
        inferred = bool(page)
    return {"public_page": page, "public_page_inferred": inferred}
