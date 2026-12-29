import logging

import pytest

from app.services.marketing_permission_logs import protect_permission_logs


@pytest.mark.parametrize("action", ["", "/confirm", "/decline"])
def test_permission_capability_redacted_from_both_http_log_formats(action):
    protect_permission_logs()
    protect_permission_logs()
    prefix = "/api/v1/public/email-marketing/permission/"
    path = prefix + "example-signed-capability" + action
    for name, msg, args in (
        ("uvicorn.access", '%s - "%s %s HTTP/%s" %d', ("local", "POST", path + "?ignored=private", "1.1", 200)),
        ("qc", "%s %s: transaction aborted (SQLSTATE %s) after retries; answering 503", ("POST", path, "40001")),
    ):
        record = logging.getLogger(name).makeRecord(name, logging.INFO, "", 0, msg, args, None)
        assert logging.getLogger(name).filter(record)
        rendered = record.getMessage()
        assert prefix + "[redacted]" + action in rendered
        assert "example-signed-capability" not in rendered and "ignored=private" not in rendered


def test_ordinary_http_route_keeps_existing_log_format():
    protect_permission_logs()
    logger = logging.getLogger("uvicorn.access")
    record = logger.makeRecord(logger.name, logging.INFO, "", 0, "%s", ("/api/v1/ready",), None)
    assert logger.filter(record) and record.getMessage() == "/api/v1/ready"


_SEARCH = "/api/v1/public/ultraflex/search-events"
_ACCESS = '%s - "%s %s HTTP/%s" %d'


@pytest.mark.parametrize(
    ("suffix", "method", "status"),
    [("", "POST", 204), ("?ignored=private", "POST", 400),
     ("/?ignored=private", "OPTIONS", 307), ("//?ignored=private", "POST", 307)],
)
def test_search_access_log_omits_network_address_and_query(suffix, method, status):
    protect_permission_logs()
    protect_permission_logs()
    logger = logging.getLogger("uvicorn.access")
    args = ("192.0.2.42:60412", method, _SEARCH + suffix, "1.1", status)
    record = logger.makeRecord(logger.name, logging.INFO, "", 0, _ACCESS, args, None)
    assert logger.filter(record)
    assert record.args == ("[anonymous]", method, _SEARCH, "1.1", status)
    assert record.getMessage() == f'[anonymous] - "{method} {_SEARCH} HTTP/1.1" {status}'


def test_search_conflict_log_preserves_only_route_and_error_context():
    protect_permission_logs()
    logger = logging.getLogger("qc")
    args = ("POST", _SEARCH + "?ignored=private", "40001")
    record = logger.makeRecord(logger.name, logging.WARNING, "", 0, "%s %s %s", args, None)
    assert logger.filter(record)
    assert record.getMessage() == f"POST {_SEARCH} 40001"


@pytest.mark.parametrize("path", [_SEARCH + "-other", _SEARCH + "/other", "/api/v1/ready"])
def test_search_filter_does_not_change_other_route_access_logs(path):
    protect_permission_logs()
    logger = logging.getLogger("uvicorn.access")
    args = ("192.0.2.42:60412", "GET", path + "?mode=check", "1.1", 200)
    record = logger.makeRecord(logger.name, logging.INFO, "", 0, _ACCESS, args, None)
    assert logger.filter(record)
    assert record.args == args
