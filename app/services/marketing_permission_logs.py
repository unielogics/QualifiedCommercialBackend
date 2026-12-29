"""Protect preference capabilities and anonymous Search receipts in HTTP logs."""
import logging

_PREFIX = "/api/v1/public/email-marketing/permission/"
_SEARCH_EVENTS = "/api/v1/public/ultraflex/search-events"


class _PermissionPathFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.args, tuple):
            # Even a rejected request can reach the access logger with its full query.
            # Preserve method, protocol and status, never the Search visitor's address.
            args = record.args
            if record.name == "uvicorn.access" and len(args) == 5 and _search_path(args[2]):
                record.args = ("[anonymous]", args[1], _SEARCH_EVENTS, args[3], args[4])
                return True
            if record.name == "qc" and len(args) == 3 and _search_path(args[1]):
                record.args = (args[0], _SEARCH_EVENTS, args[2])
                return True
            # Uvicorn and our conflict handler both log the path as a format argument.
            for index, arg in enumerate(record.args):
                if isinstance(arg, str) and arg.startswith(_PREFIX):
                    route = arg[len(_PREFIX):].partition("?")[0]
                    _, _, action = route.partition("/")
                    suffix = "/" + action if action in {"confirm", "decline"} else ""
                    record.args = (*record.args[:index], _PREFIX + "[redacted]" + suffix, *record.args[index + 1:])
        return True


def _search_path(value: object) -> bool:
    return isinstance(value, str) and value.partition("?")[0].rstrip("/") == _SEARCH_EVENTS


def protect_permission_logs() -> None:
    for name in ("uvicorn.access", "qc"):
        logger = logging.getLogger(name)
        if not any(isinstance(f, _PermissionPathFilter) for f in logger.filters):
            logger.addFilter(_PermissionPathFilter())
