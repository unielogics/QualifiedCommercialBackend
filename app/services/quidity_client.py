"""HTTPS-only Quidity client. Provider messages and rejected inputs never reach logs/UI."""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from datetime import UTC, datetime

import httpx

from app.config import get_settings

SANDBOX_URL = "https://portal.quidity.fund/api/partner/sandbox/v1"
LIVE_URL = "https://portal.quidity.fund/api/partner/v1"
MAX_DOCUMENT_BYTES = 25_000_000
FILE_CONTENT_TYPES = {
    "application/pdf": {".pdf"},
    "image/png": {".png"},
    "image/jpeg": {".jpg", ".jpeg"},
    "image/tiff": {".tif", ".tiff"},
}
DOCUMENT_TYPES = frozenset(
    {
        "bank_statement", "bank_statement_mtd", "drivers_license", "voided_check",
        "tax_return", "financial_statement", "business_license", "lease_agreement",
        "mortgage_statement", "landlord_reference", "payoff_letter", "signed_application", "other",
    }
)
OBSERVATION_OPERATIONS = frozenset({"create_application", "get_application", "upload_document"})
OBSERVATION_STAGES = frozenset({
    "preflight", "transport", "http_status", "envelope", "application_identity",
    "application_metadata", "document_metadata", "receipt_match", "confirmed",
})
OBSERVATION_REASONS = frozenset({
    "not_configured", "environment_changed", "invalid_reference", "invalid_document",
    "connect_error", "connect_timeout", "pool_timeout", "read_timeout", "read_error",
    "write_timeout", "write_error", "protocol_error", "transport_error",
    "unexpected_http_status", "provider_rejected", "invalid_json", "invalid_envelope",
    "success_flag_missing", "data_missing", "reference_mismatch", "environment_mismatch",
    "external_reference_mismatch", "product_mismatch", "invalid_application_metadata",
    "invalid_document_metadata", "file_name_mismatch", "document_type_mismatch",
    "size_mismatch", "statement_month_mismatch",
})
MONTH_NAMES = (
    "January", "February", "March", "April", "May", "June",
    "July", "August", "September", "October", "November", "December",
)


def configuration() -> tuple[str, str, str]:
    settings = get_settings()
    base = settings.quidity_partner_base_url.rstrip("/")
    key = settings.quidity_flex_api_key
    if key is None:
        key = settings.quidity_partner_api_key
    if base not in {SANDBOX_URL, LIVE_URL}:
        raise ValueError("Use Quidity's documented HTTPS sandbox or production URL.")
    environment = "sandbox" if base == SANDBOX_URL else "live"
    if key and not key.startswith("qd_test_" if environment == "sandbox" else "qd_live_"):
        raise ValueError("The Quidity key and environment do not match.")
    return base, key, environment


def configured() -> bool:
    try:
        return bool(configuration()[1])
    except ValueError:
        return False


def environment() -> str:
    return "live" if get_settings().quidity_partner_base_url.rstrip("/") == LIVE_URL else "sandbox"


def safe_identifier(value, maximum=120):
    return (
        value
        if isinstance(value, str)
        and len(value) <= maximum
        and re.fullmatch(r"[A-Za-z0-9_:.\-]+", value)
        else None
    )


def safe_request_id(value):
    value = safe_identifier(value)
    if value and (
        re.search(r"qd_(?:test|live)_|bearer", value, re.I)
        or re.fullmatch(r"(?:\d{9}|\d{3}-\d{2}-\d{4})", value)
    ):
        return None
    return value


@dataclass
class QuidityError(Exception):
    code: str
    retryable: bool = False
    request_id: str | None = None
    retry_after: int = 60
    ambiguous: bool = False
    observation: dict | None = None

    def __str__(self):
        return self.code


ERROR_MESSAGES = {
    "not_configured": "Quidity submission is not configured for this environment.",
    "environment_changed": "The saved submission uses a different Quidity environment. Restore its configuration before retrying.",
    "duplicate_application": "Quidity already has an open application for this business. Contact Quidity with the request ID.",
    "duplicate_external_reference": "Quidity already has this file reference. Contact Quidity to reconcile the existing application.",
    "validation_error": "Quidity requires corrections to the application. Review its fields before trying again.",
    "idempotency_key_reused": "Quidity could not reconcile this retry. Contact Quidity with the request ID.",
    "invalid_api_key": "The Quidity API credential needs administrator attention.",
    "credential_revoked": "The Quidity API credential needs administrator attention.",
    "environment_mismatch": "The Quidity credential does not match the selected environment.",
    "insufficient_permissions": "The Quidity credential does not permit application submission.",
    "invalid_response": "Quidity's response could not be confirmed. The saved request will be retried safely.",
    "network_error": "Quidity could not be reached. The saved request will be retried safely.",
    "rate_limited": "Quidity is temporarily limiting requests. The saved request will be retried.",
    "request_in_progress": "Quidity is processing this request. The saved request will be retried safely.",
    "internal_error": "Quidity is temporarily unavailable. The saved request will be retried.",
    "encryption_unavailable": "The secure application snapshot could not be opened. Administrator attention is required.",
    "invalid_reference": "The saved Quidity application reference could not be verified.",
    "invalid_document": "The document type, filename, format, size or month is not supported.",
    "application_not_found": "The saved application was not found in this Quidity environment.",
    "application_closed": "The Quidity application is closed and cannot receive documents.",
    "file_too_large": "The document exceeds Quidity's 25 MB upload limit.",
    "document_rejected": "Quidity rejected the document. Review its format and classification.",
    "upload_outcome_unknown": "The document may already have reached Quidity. Reconcile its receipt before another upload.",
}


def _existing_application_config(
    reference_id: str, saved_environment: str, expected_external_reference: str
) -> tuple[str, str]:
    try:
        base, key, current = configuration()
    except ValueError:
        raise QuidityError("not_configured") from None
    if current != saved_environment:
        raise QuidityError("environment_changed")
    if not key:
        raise QuidityError("not_configured")
    prefix = "QDS-" if saved_environment == "sandbox" else "QD-"
    if (
        not isinstance(reference_id, str)
        or len(reference_id) > 64
        or not re.fullmatch(re.escape(prefix) + r"[A-Z0-9]+", reference_id)
        or not safe_identifier(expected_external_reference, 64)
    ):
        raise QuidityError("invalid_reference")
    return base, key


def _text(value, maximum: int, *, allow_empty: bool = False) -> str:
    if (
        not isinstance(value, str)
        or (not value and not allow_empty)
        or len(value) > maximum
        or any(ord(character) < 32 or ord(character) == 127 for character in value)
    ):
        raise ValueError
    return value


def _file_name(value) -> str:
    value = _text(value, 150)
    if any(character in value for character in '/\\:"') or value in {".", ".."}:
        raise ValueError
    return value


def _statement_month(value) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"\d{4}-(0[1-9]|1[0-2])", value):
        raise ValueError
    return value


def _received_at(value) -> str:
    value = _text(value, 50)
    if datetime.fromisoformat(value.replace("Z", "+00:00")).tzinfo is None:
        raise ValueError
    return value


def _document_metadata(value: dict, *, receipt: bool = False) -> dict:
    if not isinstance(value, dict):
        raise ValueError
    result = {
        "file_name": _file_name(value.get("file_name")),
        "category": _text(value.get("category"), 200),
        "received_at": _received_at(value.get("received_at")),
    }
    if "document_type" in value or receipt:
        if value.get("document_type") not in DOCUMENT_TYPES:
            raise ValueError
        result["document_type"] = value["document_type"]
    if "size_bytes" in value or receipt:
        size = value.get("size_bytes")
        if type(size) is not int or not 0 < size <= MAX_DOCUMENT_BYTES:
            raise ValueError
        result["size_bytes"] = size
    if value.get("statement_month") is not None:
        result["statement_month"] = _statement_month(value["statement_month"])
    return result


def _text_list(value) -> list[str]:
    if not isinstance(value, list) or len(value) > 500:
        raise ValueError
    return [_text(item, 300) for item in value]


def _application_metadata(
    value: dict, reference_id: str, saved_environment: str, expected_external_reference: str
) -> dict:
    if (
        not isinstance(value, dict)
        or value.get("reference_id") != reference_id
        or value.get("environment") != saved_environment
        or value.get("external_reference_id") != expected_external_reference
        or value.get("product", "two_year_term_loan") != "two_year_term_loan"
    ):
        raise ValueError
    status = value.get("status")
    if not isinstance(status, str) or not re.fullmatch(r"[a-z][a-z0-9_]{0,59}", status):
        raise ValueError
    documents = value.get("documents_received")
    underwriting = value.get("underwriting")
    readiness = value.get("underwriting_readiness")
    if (
        not isinstance(documents, list)
        or len(documents) > 500
        or not isinstance(underwriting, dict)
        or type(underwriting.get("submitted")) is not bool
        or not isinstance(readiness, dict)
        or type(readiness.get("ready")) is not bool
    ):
        raise ValueError
    return {
        "reference_id": reference_id,
        "external_reference_id": expected_external_reference,
        "environment": saved_environment,
        "status": status,
        "documents_received": [_document_metadata(document) for document in documents],
        "documents_outstanding": _text_list(value.get("documents_outstanding")),
        "underwriting": {"submitted": underwriting["submitted"]},
        "underwriting_readiness": {
            "ready": readiness["ready"],
            "missing_required": _text_list(readiness.get("missing_required")),
            "recommended": _text_list(readiness.get("recommended")),
        },
    }


def _observation(operation):
    return {
        "operation": operation, "request_started_at": None, "request_finished_at": None,
        "http_status": None, "request_id": None, "response_received": False,
        "validation_stage": "preflight", "validation_reason": None, "document_metadata": {},
    }


def _observed_error(error, observation, stage, reason):
    observation["validation_stage"], observation["validation_reason"] = stage, reason
    error.observation = observation
    return error


def _bank_statement_display_name(document_type, content_type, statement_month):
    if document_type == "bank_statement" and content_type == "application/pdf" and statement_month:
        year, month = statement_month.split("-")
        return f"Bank Statement {MONTH_NAMES[int(month) - 1]} {year}.pdf"
    return None


def _observed_document(value, requested_file_name=None, known_display_name=None):
    """Retain diagnostic facts, never an arbitrary provider filename or free text."""
    if not isinstance(value, dict):
        return {}
    safe = {}
    if isinstance(value.get("document_type"), str) and value["document_type"] in DOCUMENT_TYPES:
        safe["document_type"] = value["document_type"]
    size = value.get("size_bytes")
    if type(size) is int and 0 < size <= MAX_DOCUMENT_BYTES:
        safe["size_bytes"] = size
    for field, validate in (("statement_month", _statement_month), ("received_at", _received_at)):
        try:
            safe[field] = validate(value.get(field))
        except (ValueError, TypeError):
            pass
    try:
        name = _file_name(value.get("file_name"))
    except (ValueError, TypeError):
        return safe
    opaque_name = re.fullmatch(
        r"QC-[a-fA-F0-9]{8}(?:-[a-fA-F0-9]{4}){3}-[a-fA-F0-9]{12}\.(?:pdf|png|jpe?g|tiff?)", name
    )
    statement_name = re.fullmatch(
        r"Bank Statement (?:" + "|".join(MONTH_NAMES) + r") \d{4}\.pdf", name
    )
    if opaque_name or statement_name:
        safe["file_name"] = name
    else:
        safe["file_name_fingerprint"] = hashlib.sha256(name.encode("utf-8", errors="surrogatepass")).hexdigest()
    if requested_file_name is not None:
        safe["file_name_matches_requested"] = name == requested_file_name
        safe["file_name_matches_known_display"] = name == known_display_name
    return safe


async def _request(method, url, *, observation, timeout, upload=False, **kwargs):
    try:
        async with httpx.AsyncClient(timeout=timeout, follow_redirects=False) as client:
            observation["request_started_at"] = datetime.now(UTC).isoformat()
            response = await client.request(method, url, **kwargs)
            observation.update(
                request_finished_at=datetime.now(UTC).isoformat(), response_received=True,
                http_status=response.status_code,
                request_id=safe_request_id(response.headers.get("X-Request-Id")),
            )
    except httpx.HTTPError as error:
        if observation["request_started_at"] and not observation["request_finished_at"]:
            observation["request_finished_at"] = datetime.now(UTC).isoformat()
        reason = next((name for kind, name in (
            (httpx.ConnectTimeout, "connect_timeout"), (httpx.ConnectError, "connect_error"),
            (httpx.PoolTimeout, "pool_timeout"), (httpx.ReadTimeout, "read_timeout"),
            (httpx.ReadError, "read_error"), (httpx.WriteTimeout, "write_timeout"),
            (httpx.WriteError, "write_error"), (httpx.ProtocolError, "protocol_error"),
        ) if isinstance(error, kind)), "transport_error")
        unsent = isinstance(error, (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout))
        failure = (
            QuidityError("upload_outcome_unknown", request_id=observation["request_id"], ambiguous=True)
            if upload and not unsent else QuidityError("network_error", retryable=True, request_id=observation["request_id"])
        )
        raise _observed_error(failure, observation, "transport", reason) from None
    return response


class _ResponseInvalid(ValueError):
    def __init__(self, stage, reason):
        self.stage, self.reason = stage, reason


def _checked_application(value, reference_id, saved_environment, expected_external_reference):
    if isinstance(value, dict):
        for field, expected, reason in (
            ("reference_id", reference_id, "reference_mismatch"),
            ("environment", saved_environment, "environment_mismatch"),
            ("external_reference_id", expected_external_reference, "external_reference_mismatch"),
            ("product", "two_year_term_loan", "product_mismatch"),
        ):
            if value.get(field, "two_year_term_loan" if field == "product" else None) != expected:
                raise _ResponseInvalid("application_identity", reason)
    try:
        return _application_metadata(value, reference_id, saved_environment, expected_external_reference)
    except (ValueError, TypeError):
        raise _ResponseInvalid("application_metadata", "invalid_application_metadata") from None


def _response_data(
    response: httpx.Response, *, upload: bool, observation,
    requested_file_name=None, known_display_name=None,
) -> tuple[dict, str | None]:
    request_id = safe_request_id(response.headers.get("X-Request-Id"))
    json_valid = True
    try:
        body = response.json()
    except ValueError:
        body = None
        json_valid = False
    if isinstance(body, dict):
        request_id = safe_request_id(body.get("request_id")) or request_id
    observation["request_id"] = request_id
    data = body.get("data") if isinstance(body, dict) else None
    if upload and isinstance(data, dict):
        observation["document_metadata"] = _observed_document(
            data.get("document"), requested_file_name, known_display_name
        )
    allowed_status = response.status_code in ({200, 201} if upload else {200})
    if allowed_status and isinstance(body, dict):
        if body.get("success") is True and isinstance(body.get("data"), dict):
            return body["data"], request_id
    stage, reason = "http_status", "unexpected_http_status"
    if allowed_status:
        stage = "envelope"
        reason = (
            "invalid_json" if not json_valid else "invalid_envelope" if not isinstance(body, dict)
            else "success_flag_missing" if body.get("success") is not True else "data_missing"
        )
    error = body.get("error") if isinstance(body, dict) else None
    raw_code = error.get("code") if isinstance(error, dict) else None
    try:
        retry_after = min(3600, max(5, int(response.headers.get("Retry-After", "60"))))
    except ValueError:
        retry_after = 60
    # Unlike application creation, uploads have no documented idempotency guarantee.
    # An unclear response after sending must never enter an automatic retry loop.
    ambiguous = upload and (
        response.status_code < 400
        or response.status_code == 408
        or response.status_code >= 500
        or raw_code == "request_in_progress"
    )
    if ambiguous:
        raise _observed_error(
            QuidityError("upload_outcome_unknown", request_id=request_id, ambiguous=True),
            observation, stage, reason,
        )
    code = {
        404: "application_not_found", 413: "file_too_large",
        422: "document_rejected" if upload else "validation_error", 429: "rate_limited",
    }.get(response.status_code)
    if not code:
        code = raw_code if isinstance(raw_code, str) and raw_code in ERROR_MESSAGES else "provider_rejected"
    retryable = response.status_code in {408, 429} or response.status_code >= 500
    if response.is_success:
        code, retryable = "invalid_response", True
    raise _observed_error(
        QuidityError(code, retryable, request_id, retry_after), observation, stage, reason,
    )


async def get_application(
    reference_id: str, saved_environment: str, *, expected_external_reference: str
) -> dict:
    """Read only the saved application's allowlisted status and document metadata."""
    observation = _observation("get_application")
    try:
        base, key = _existing_application_config(
            reference_id, saved_environment, expected_external_reference
        )
    except QuidityError as error:
        raise _observed_error(error, observation, "preflight", error.code) from None
    response = await _request(
        "GET", base + "/applications/" + reference_id, observation=observation,
        timeout=httpx.Timeout(25.0, connect=8.0),
        headers={"X-API-Key": key, "Accept": "application/json"},
    )
    data, request_id = _response_data(response, upload=False, observation=observation)
    try:
        safe = _checked_application(
            data, reference_id, saved_environment, expected_external_reference
        )
    except _ResponseInvalid as error:
        raise _observed_error(
            QuidityError("invalid_response", retryable=True, request_id=request_id),
            observation, error.stage, error.reason,
        ) from None
    observation["validation_stage"] = "confirmed"
    return {"request_id": request_id, "data": safe, "observation": observation}


async def upload_document(
    reference_id: str,
    saved_environment: str,
    *,
    expected_external_reference: str,
    content: bytes,
    file_name: str,
    content_type: str,
    document_type: str,
    statement_month: str | None = None,
    description: str | None = None,
) -> dict:
    """Send once; a caller must reconcile every ambiguous outcome before another upload."""
    observation = _observation("upload_document")
    try:
        base, key = _existing_application_config(
            reference_id, saved_environment, expected_external_reference
        )
    except QuidityError as error:
        raise _observed_error(error, observation, "preflight", error.code) from None
    try:
        _file_name(file_name)
        if (
            not isinstance(content, bytes)
            or not 0 < len(content) <= MAX_DOCUMENT_BYTES
            or document_type not in DOCUMENT_TYPES
            or content_type not in FILE_CONTENT_TYPES
            or "." + file_name.rsplit(".", 1)[-1].lower() not in FILE_CONTENT_TYPES[content_type]
        ):
            raise ValueError
        if statement_month is not None:
            _statement_month(statement_month)
        if description is not None:
            _text(description, 200, allow_empty=True)
    except (ValueError, TypeError):
        raise _observed_error(
            QuidityError("invalid_document"), observation, "preflight", "invalid_document"
        ) from None
    form = {"document_type": document_type}
    if statement_month is not None:
        form["statement_month"] = statement_month
    if description is not None:
        form["description"] = description
    response = await _request(
        "POST", base + "/applications/" + reference_id + "/documents",
        observation=observation, upload=True, timeout=httpx.Timeout(60.0, connect=8.0),
        data=form, files={"file": (file_name, content, content_type)},
        headers={"X-API-Key": key, "Accept": "application/json"},
    )
    display_name = _bank_statement_display_name(document_type, content_type, statement_month)
    data, request_id = _response_data(
        response, upload=True, observation=observation,
        requested_file_name=file_name, known_display_name=display_name,
    )
    try:
        try:
            document = _document_metadata(data.get("document"), receipt=True)
        except (ValueError, TypeError):
            raise _ResponseInvalid("document_metadata", "invalid_document_metadata") from None
        application = _checked_application(
            data.get("application"), reference_id, saved_environment, expected_external_reference
        )
        # Direct POST receipts may use the verified deterministic monthly display
        # name. Duplicate GET labels still cannot reconcile an uncertain upload.
        for matches, reason in (
            (document["file_name"] in {file_name, display_name}, "file_name_mismatch"),
            (document["document_type"] == document_type, "document_type_mismatch"),
            (document["size_bytes"] == len(content), "size_mismatch"),
            ("statement_month" not in document or document["statement_month"] == statement_month, "statement_month_mismatch"),
        ):
            if not matches:
                raise _ResponseInvalid("receipt_match", reason)
    except _ResponseInvalid as error:
        raise _observed_error(
            QuidityError("upload_outcome_unknown", request_id=request_id, ambiguous=True),
            observation, error.stage, error.reason,
        ) from None
    observation["validation_stage"] = "confirmed"
    return {
        "request_id": request_id, "data": {"document": document, "application": application},
        "observation": observation,
    }


async def create_application(payload: dict, idempotency_key: str, saved_environment: str) -> dict:
    observation = _observation("create_application")
    try:
        base, key, current = configuration()
    except ValueError:
        raise _observed_error(
            QuidityError("not_configured"), observation, "preflight", "not_configured"
        ) from None
    if current != saved_environment:
        raise _observed_error(
            QuidityError("environment_changed"), observation, "preflight", "environment_changed"
        )
    if not key:
        raise _observed_error(
            QuidityError("not_configured"), observation, "preflight", "not_configured"
        )
    response = await _request(
        "POST", base + "/applications", observation=observation,
        timeout=httpx.Timeout(25.0, connect=8.0), json=payload,
        headers={
            "X-API-Key": key, "Idempotency-Key": idempotency_key, "Accept": "application/json",
        },
    )
    request_id = safe_request_id(response.headers.get("X-Request-Id"))
    try:
        body = response.json()
    except ValueError:
        raise _observed_error(
            QuidityError("invalid_response", retryable=True, request_id=request_id),
            observation, "envelope", "invalid_json",
        ) from None
    if not isinstance(body, dict):
        raise _observed_error(
            QuidityError("invalid_response", retryable=True, request_id=request_id),
            observation, "envelope", "invalid_envelope",
        )
    request_id = safe_request_id(body.get("request_id")) or request_id
    observation["request_id"] = request_id
    if response.is_success and body.get("success") is True:
        data = body.get("data")
        prefix = "QDS-" if saved_environment == "sandbox" else "QD-"
        if not isinstance(data, dict):
            raise _observed_error(
                QuidityError("invalid_response", retryable=True, request_id=request_id),
                observation, "envelope", "data_missing",
            )
        if (
            not safe_identifier(data.get("reference_id"), 64)
            or not data["reference_id"].startswith(prefix)
        ):
            raise _observed_error(
                QuidityError("invalid_response", retryable=True, request_id=request_id),
                observation, "application_identity", "reference_mismatch",
            )
        if data.get("environment") != saved_environment:
            raise _observed_error(
                QuidityError("invalid_response", retryable=True, request_id=request_id),
                observation, "application_identity", "environment_mismatch",
            )
        if data.get("external_reference_id") not in (None, payload.get("external_reference_id")):
            raise _observed_error(
                QuidityError("invalid_response", retryable=True, request_id=request_id),
                observation, "application_identity", "external_reference_mismatch",
            )
        observation["validation_stage"] = "confirmed"
        return {"request_id": request_id, "data": data, "observation": observation}
    raw_code = (
        (body.get("error") or {}).get("code") if isinstance(body.get("error"), dict) else None
    )
    code = raw_code if isinstance(raw_code, str) and raw_code in ERROR_MESSAGES else "provider_rejected"
    retryable = (
        response.status_code in {408, 429}
        or response.status_code >= 500
        or raw_code == "request_in_progress"
    )
    try:
        retry_after = min(3600, max(5, int(response.headers.get("Retry-After", "60"))))
    except ValueError:
        retry_after = 60
    stage, reason = (
        ("envelope", "success_flag_missing") if response.is_success
        else ("http_status", "provider_rejected")
    )
    raise _observed_error(
        QuidityError(code, retryable, request_id, retry_after), observation, stage, reason,
    )
