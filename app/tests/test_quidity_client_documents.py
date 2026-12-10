"""Public OpenAPI HTTP contracts; all transport responses and file bytes are synthetic."""

from copy import deepcopy
from email import policy
from email.parser import BytesParser
from types import SimpleNamespace

import httpx
import pytest

from app.services import quidity_client as client

REFERENCE = "QDS-SYNTHETIC01"
EXTERNAL = "qc:synthetic-document-contract"
FILE_NAME = "qc-transfer-synthetic01.pdf"
CONTENT = b"%PDF-1.4\nSynthetic document contract fixture\n%%EOF"
PRIVATE = "never-expose-provider-private-content"
NOW = "2026-12-10T14:00:00Z"


def application(environment="sandbox"):
    return {
        "reference_id": REFERENCE if environment == "sandbox" else "QD-SYNTHETIC01",
        "external_reference_id": EXTERNAL,
        "environment": environment,
        "product": "two_year_term_loan",
        "status": "pending_info_docs",
        "documents_received": [
            {"category": "Business bank statements", "file_name": FILE_NAME, "received_at": NOW}
        ],
        "documents_outstanding": ["Driver's License (all owners)", "Voided Business Check"],
        "underwriting": {"submitted": False, "internal_note": PRIVATE},
        "underwriting_readiness": {
            "ready": True,
            "missing_required": [],
            "recommended": ["3 months of business bank statements are expected (1 file(s) uploaded)"],
            "internal_note": PRIVATE,
        },
        "business": {"private": PRIVATE},
        "owners": [{"private": PRIVATE}],
    }


def document(**changes):
    result = {
        "document_type": "bank_statement",
        "category": "Business bank statements",
        "file_name": FILE_NAME,
        "size_bytes": len(CONTENT),
        "received_at": NOW,
        "description": PRIVATE,
        "internal_note": PRIVATE,
    }
    result.update(changes)
    return result


def success(data, status=200):
    return httpx.Response(
        status, json={"success": True, "request_id": "req_synthetic", "data": data}
    )


@pytest.fixture
def transport(monkeypatch):
    monkeypatch.setattr(
        client,
        "get_settings",
        lambda: SimpleNamespace(
            quidity_partner_api_key="qd_test_synthetic_http_only",
            quidity_partner_base_url=client.SANDBOX_URL,
        ),
    )
    actual = httpx.AsyncClient
    requests = []

    def install(handler):
        def wrapped(request):
            requests.append(request)
            return handler(request)

        def factory(**kwargs):
            assert kwargs["follow_redirects"] is False
            assert kwargs["timeout"].connect == 8.0
            return actual(transport=httpx.MockTransport(wrapped), **kwargs)

        monkeypatch.setattr(client.httpx, "AsyncClient", factory)
        return requests

    return install


async def read(**changes):
    values = {"reference_id": REFERENCE, "saved_environment": "sandbox", "expected_external_reference": EXTERNAL}
    values.update(changes)
    return await client.get_application(**values)


async def upload(**changes):
    values = {
        "reference_id": REFERENCE,
        "saved_environment": "sandbox",
        "expected_external_reference": EXTERNAL,
        "content": CONTENT,
        "file_name": FILE_NAME,
        "content_type": "application/pdf",
        "document_type": "bank_statement",
    }
    values.update(changes)
    return await client.upload_document(**values)


@pytest.mark.parametrize("environment", ["sandbox", "live"])
async def test_get_uses_only_documented_environment_and_allowlisted_metadata(transport, monkeypatch, environment):
    base = client.SANDBOX_URL if environment == "sandbox" else client.LIVE_URL
    key = "qd_test_synthetic_http_only" if environment == "sandbox" else "qd_live_synthetic_http_only"
    monkeypatch.setattr(
        client, "get_settings", lambda: SimpleNamespace(quidity_partner_base_url=base, quidity_partner_api_key=key)
    )
    payload = application(environment)
    requests = transport(lambda request: success(payload))
    result = await read(reference_id=payload["reference_id"], saved_environment=environment)
    assert len(requests) == 1
    assert requests[0].method == "GET"
    assert str(requests[0].url) == base + "/applications/" + payload["reference_id"]
    assert requests[0].headers["X-API-Key"] == key
    assert "Idempotency-Key" not in requests[0].headers
    assert PRIVATE not in repr(result)
    assert set(result["data"]) == {
        "reference_id", "external_reference_id", "environment", "status", "documents_received",
        "documents_outstanding", "underwriting", "underwriting_readiness",
    }
    assert result["data"]["documents_received"] == payload["documents_received"]
    # Do not turn the provider's one-file readiness into three verified months.
    assert result["data"]["underwriting_readiness"]["ready"] is True
    assert len(result["data"]["documents_received"]) == 1
    assert "statement_month" not in result["data"]["documents_received"][0]
    assert "size_bytes" not in result["data"]["documents_received"][0]
    assert "document_type" not in result["data"]["documents_received"][0]


async def test_get_retains_only_evidence_actually_returned_for_reconciliation(transport):
    payload = application()
    payload["documents_received"] = [document(statement_month="2026-11")]
    transport(lambda request: success(payload))
    result = (await read())["data"]["documents_received"][0]
    assert result == {
        "file_name": FILE_NAME, "document_type": "bank_statement", "size_bytes": len(CONTENT),
        "category": "Business bank statements", "received_at": NOW, "statement_month": "2026-11",
    }


@pytest.mark.parametrize("field,value", [
    ("reference_id", "QDS-OTHER01"), ("environment", "live"),
    ("external_reference_id", "qc:other-file"), ("external_reference_id", None),
    ("product", "another_product"), ("status", PRIVATE + "\n"),
    ("documents_received", None), ("underwriting", {"submitted": "false"}),
    ("underwriting_readiness", {"ready": "true"}),
])
async def test_get_refuses_wrong_identity_or_unverifiable_status(transport, field, value):
    payload = application()
    payload[field] = value
    requests = transport(lambda request: success(payload))
    with pytest.raises(client.QuidityError) as error:
        await read()
    assert error.value.code == "invalid_response"
    assert error.value.retryable is True
    assert error.value.ambiguous is False
    assert len(requests) == 1


@pytest.mark.parametrize("changes", [
    {"saved_environment": "live"}, {"reference_id": "QD-WRONGENV"},
    {"reference_id": "QDS-SYNTHETIC/../../private"}, {"reference_id": "https://other.example"},
    {"expected_external_reference": "bad reference\n"}, {"expected_external_reference": ""},
])
async def test_request_identity_guards_prevent_any_send(transport, changes):
    requests = transport(lambda request: pytest.fail("Identity failure must not send"))
    for operation in [read, upload]:
        with pytest.raises(client.QuidityError) as error:
            await operation(**changes)
        assert error.value.ambiguous is False
        assert error.value.retryable is False
    assert requests == []


@pytest.mark.parametrize("base,key", [
    ("http://portal.quidity.fund/api/partner/sandbox/v1", "qd_test_synthetic"),
    ("https://other.example/api/partner/sandbox/v1", "qd_test_synthetic"),
    (client.SANDBOX_URL, "qd_live_synthetic"), (client.SANDBOX_URL, ""),
])
async def test_bad_configuration_never_sends_credentials(transport, monkeypatch, base, key):
    requests = transport(lambda request: pytest.fail("Configuration failure must not send"))
    monkeypatch.setattr(
        client, "get_settings", lambda: SimpleNamespace(quidity_partner_base_url=base, quidity_partner_api_key=key)
    )
    with pytest.raises(client.QuidityError) as error:
        await upload()
    assert error.value.code == "not_configured"
    assert requests == []


async def test_upload_multipart_preserves_exact_stable_correlation_and_receipt(transport):
    payload = {"document": document(statement_month="2026-11"), "application": application()}
    requests = transport(lambda request: success(payload, 201))
    result = await upload(statement_month="2026-11", description="QC transfer synthetic01")
    assert len(requests) == 1
    request = requests[0]
    assert request.method == "POST"
    assert str(request.url) == client.SANDBOX_URL + "/applications/" + REFERENCE + "/documents"
    assert "Idempotency-Key" not in request.headers
    message = BytesParser(policy=policy.default).parsebytes(
        b"Content-Type: " + request.headers["Content-Type"].encode() + b"\r\nMIME-Version: 1.0\r\n\r\n" + request.read()
    )
    parts = {part.get_param("name", header="content-disposition"): part for part in message.iter_parts()}
    assert set(parts) == {"document_type", "statement_month", "description", "file"}
    assert parts["document_type"].get_payload(decode=True) == b"bank_statement"
    assert parts["statement_month"].get_payload(decode=True) == b"2026-11"
    assert parts["description"].get_payload(decode=True) == b"QC transfer synthetic01"
    assert parts["file"].get_filename() == FILE_NAME
    assert parts["file"].get_content_type() == "application/pdf"
    assert parts["file"].get_payload(decode=True) == CONTENT
    assert result["data"]["document"]["file_name"] == FILE_NAME
    assert result["data"]["document"]["statement_month"] == "2026-11"
    assert PRIVATE not in repr(result)


async def test_upload_omits_absent_optionals_and_accepts_documented_empty_description(transport):
    requests = transport(lambda request: success({"document": document(), "application": application()}, 201))
    await upload()
    assert b'name="statement_month"' not in requests[0].read()
    assert b'name="description"' not in requests[0].read()
    await upload(description="")
    assert b'name="description"' in requests[1].read()


async def test_direct_monthly_bank_pdf_receipt_matches_confirmed_provider_shape(transport):
    display_name = "Bank Statement September 2026.pdf"
    receipt = {
        "document_type": "bank_statement",
        "category": "Last 3 months business bank statements (or connect bank with Plaid)",
        "file_name": display_name,
        "size_bytes": len(CONTENT),
        "received_at": "2026-12-10T13:20:38.346995+00:00",
    }
    app = application()
    app["documents_received"] = [
        {key: receipt[key] for key in ("category", "file_name", "received_at")}
    ]
    requests = transport(lambda request: success({"document": receipt, "application": app}, 201))
    result = await upload(statement_month="2026-09")
    assert result["data"]["document"] == receipt
    assert result["data"]["document"]["file_name"] != FILE_NAME
    assert "statement_month" not in result["data"]["document"]
    assert "size_bytes" not in result["data"]["application"]["documents_received"][0]
    assert len(requests) == 1


@pytest.mark.parametrize("name", [
    "Bank Statement August 2026.pdf", "Bank Statement September 2025.pdf",
    "bank statement September 2026.pdf", "Bank Statement Sept 2026.pdf",
    "Bank Statement September 2026.pdf ", "Bank Statement September 2026.png",
    "Bank Statement September 2026 (1).pdf", "Other Bank Statement September 2026.pdf",
])
async def test_monthly_bank_display_name_match_is_exact_and_not_fuzzy(transport, name):
    transport(lambda request: success({"document": document(file_name=name), "application": application()}, 201))
    with pytest.raises(client.QuidityError) as error:
        await upload(statement_month="2026-09")
    assert error.value.ambiguous is True and error.value.retryable is False


@pytest.mark.parametrize("changes", [
    {"statement_month": None},
    {"document_type": "bank_statement_mtd"},
    {"document_type": "tax_return"},
    {"content_type": "image/jpeg", "file_name": "qc-transfer-synthetic01.jpg"},
])
async def test_display_name_rule_does_not_expand_to_unknown_month_subtype_or_format(transport, changes):
    receipt = document(
        file_name="Bank Statement September 2026.pdf",
        document_type=changes.get("document_type", "bank_statement"),
    )
    transport(lambda request: success({"document": receipt, "application": application()}, 201))
    values = {"statement_month": "2026-09", **changes}
    with pytest.raises(client.QuidityError) as error:
        await upload(**values)
    assert error.value.ambiguous is True and error.value.retryable is False


@pytest.mark.parametrize("changes", [
    {"size_bytes": len(CONTENT) + 1}, {"document_type": "drivers_license"},
    {"statement_month": "2026-10"},
])
async def test_known_display_name_does_not_bypass_other_receipt_guards(transport, changes):
    receipt = document(file_name="Bank Statement September 2026.pdf", **changes)
    transport(lambda request: success({"document": receipt, "application": application()}, 201))
    with pytest.raises(client.QuidityError) as error:
        await upload(statement_month="2026-09")
    assert error.value.ambiguous is True and error.value.retryable is False


@pytest.mark.parametrize("document_type", sorted(client.DOCUMENT_TYPES))
async def test_every_documented_category_is_supported(transport, document_type):
    transport(lambda request: success({"document": document(document_type=document_type), "application": application()}, 201))
    assert (await upload(document_type=document_type))["data"]["document"]["document_type"] == document_type


@pytest.mark.parametrize("mime,extension", [
    ("application/pdf", ".pdf"), ("image/png", ".png"), ("image/jpeg", ".jpg"),
    ("image/jpeg", ".jpeg"), ("image/tiff", ".tif"), ("image/tiff", ".tiff"),
])
async def test_documented_filename_and_mime_pairs(transport, mime, extension):
    name = "qc-transfer-synthetic01" + extension
    transport(lambda request: success({"document": document(file_name=name), "application": application()}, 201))
    assert (await upload(file_name=name, content_type=mime))["data"]["document"]["file_name"] == name


@pytest.mark.parametrize("changes", [
    {"content": b""}, {"content": bytearray(b"not-bytes")}, {"file_name": "../private.pdf"},
    {"file_name": "bad\r\nname.pdf"}, {"file_name": "a" * 151 + ".pdf"},
    {"file_name": "file.docx"}, {"content_type": "text/plain"}, {"content_type": "image/png"},
    {"document_type": "unknown"}, {"statement_month": "2026-13"},
    {"statement_month": "2026-1"}, {"description": "a" * 201},
])
async def test_invalid_document_metadata_is_definitely_unsent(transport, changes):
    requests = transport(lambda request: pytest.fail("Invalid document must not send"))
    with pytest.raises(client.QuidityError) as error:
        await upload(**changes)
    assert error.value.code == "invalid_document"
    assert error.value.retryable is False and error.value.ambiguous is False
    assert requests == []


async def test_document_size_cap_is_decimal_25mb_before_network(transport):
    assert client.MAX_DOCUMENT_BYTES == 25_000_000
    requests = transport(lambda request: pytest.fail("Oversized document must not send"))
    with pytest.raises(client.QuidityError, match="invalid_document"):
        await upload(content=b"x" * (client.MAX_DOCUMENT_BYTES + 1))
    assert requests == []


@pytest.mark.parametrize("exception,retryable,ambiguous", [
    (httpx.ConnectError, True, False), (httpx.ConnectTimeout, True, False),
    (httpx.PoolTimeout, True, False), (httpx.ReadTimeout, False, True),
    (httpx.ReadError, False, True), (httpx.WriteTimeout, False, True),
    (httpx.WriteError, False, True), (httpx.RemoteProtocolError, False, True),
])
async def test_upload_transport_outcome_never_blindly_replays(transport, caplog, exception, retryable, ambiguous):
    def fail(request):
        raise exception(PRIVATE, request=request)

    requests = transport(fail)
    with pytest.raises(client.QuidityError) as error:
        await upload()
    assert error.value.retryable is retryable
    assert error.value.ambiguous is ambiguous
    assert len(requests) == 1
    assert PRIVATE not in str(error.value) + repr(error.value) + caplog.text
    assert error.value.__suppress_context__ is True


@pytest.mark.parametrize("status,raw_code,code,retryable", [
    (401, "invalid_api_key", "invalid_api_key", False),
    (403, "insufficient_permissions", "insufficient_permissions", False),
    (404, "application_not_found", "application_not_found", False),
    (409, "application_closed", "application_closed", False),
    (413, "file_too_large", "file_too_large", False),
    (422, "validation_error", "document_rejected", False),
    (429, "rate_limited", "rate_limited", True),
])
async def test_explicit_upload_rejections_are_safe_and_classified(transport, caplog, status, raw_code, code, retryable):
    requests = transport(lambda request: httpx.Response(
        status, json={"success": False, "request_id": "req_safe", "error": {"code": raw_code, "message": PRIVATE, "details": [PRIVATE]}},
        headers={"Retry-After": "12"},
    ))
    with pytest.raises(client.QuidityError) as error:
        await upload()
    assert error.value.code == code and error.value.retryable is retryable
    assert error.value.ambiguous is False
    assert error.value.request_id == "req_safe" and error.value.retry_after == 12
    assert PRIVATE not in repr(error.value) + str(error.value) + caplog.text
    assert len(requests) == 1


@pytest.mark.parametrize("status", [200, 201, 302, 408, 500, 502, 503])
async def test_uncertain_upload_response_never_becomes_retryable(transport, status):
    requests = transport(lambda request: httpx.Response(status, text=PRIVATE, headers={"X-Request-Id": "req_safe"}))
    with pytest.raises(client.QuidityError) as error:
        await upload()
    assert error.value.code == "upload_outcome_unknown"
    assert error.value.ambiguous is True and error.value.retryable is False
    assert error.value.request_id == "req_safe"
    assert len(requests) == 1


@pytest.mark.parametrize("field,value", [
    ("file_name", "qc-transfer-other.pdf"), ("document_type", "drivers_license"),
    ("size_bytes", len(CONTENT) + 1), ("size_bytes", True),
    ("statement_month", "2026-10"), ("received_at", PRIVATE),
])
async def test_mismatched_upload_receipt_remains_ambiguous(transport, field, value):
    receipt = document(**{field: value})
    transport(lambda request: success({"document": receipt, "application": application()}, 201))
    with pytest.raises(client.QuidityError) as error:
        await upload(statement_month="2026-11")
    assert error.value.code == "upload_outcome_unknown"
    assert error.value.ambiguous is True and error.value.retryable is False


@pytest.mark.parametrize("field,value", [
    ("reference_id", "QDS-OTHER01"), ("environment", "live"),
    ("external_reference_id", EXTERNAL + ":other"), ("external_reference_id", None),
])
async def test_upload_receipt_must_identify_the_saved_application(transport, field, value):
    payload = application()
    payload[field] = value
    transport(lambda request: success({"document": document(), "application": payload}, 201))
    with pytest.raises(client.QuidityError) as error:
        await upload()
    assert error.value.ambiguous is True and error.value.retryable is False


async def test_read_timeout_is_safe_to_retry_and_malicious_request_id_is_discarded(transport):
    def fail(request):
        raise httpx.ReadTimeout(PRIVATE, request=request)

    transport(fail)
    with pytest.raises(client.QuidityError) as error:
        await read()
    assert error.value.retryable is True and error.value.ambiguous is False
    transport(lambda request: httpx.Response(429, json={"error": {"code": PRIVATE}, "request_id": PRIVATE + "\n"}, headers={"Retry-After": "999999"}))
    with pytest.raises(client.QuidityError) as error:
        await read()
    assert error.value.code == "rate_limited"
    assert error.value.request_id is None and error.value.retry_after == 3600


def test_error_extension_preserves_existing_positional_create_contract():
    error = client.QuidityError("network_error", True, "req_legacy", 12)
    assert error.retryable is True and error.request_id == "req_legacy"
    assert error.retry_after == 12 and error.ambiguous is False


async def test_create_keeps_existing_idempotency_and_response_behavior(transport):
    payload = {"external_reference_id": EXTERNAL}
    provider = deepcopy(application())
    provider.pop("external_reference_id")
    requests = transport(lambda request: success(provider, 201))
    result = await client.create_application(payload, "synthetic-idempotency", "sandbox")
    assert requests[0].headers["Idempotency-Key"] == "synthetic-idempotency"
    assert result["data"] == provider
