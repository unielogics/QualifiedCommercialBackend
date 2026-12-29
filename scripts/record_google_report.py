"""Review a native Google account snapshot from private UTF-8 JSON on stdin.

python -I -B scripts/record_google_report.py [--apply]
Dry-run validation has no database reads or writes. No credential access, publisher
requests or data preview. Only the validated aggregate reaches the reporting cache.
"""

import asyncio
import json
import logging
import sys
from pathlib import Path

_LIMIT = 4_000_000


def _unique(pairs):
    data = dict(pairs)
    if len(data) != len(pairs):
        raise ValueError
    return data


def _reject(value):
    raise ValueError


def _validate(stream):
    from app.services.google_spend import GoogleInput

    raw = stream.read(_LIMIT + 1)
    if not isinstance(raw, bytes) or not 0 < len(raw) <= _LIMIT:
        raise ValueError
    data = GoogleInput.model_validate(
        json.loads(
            raw.decode("utf-8"),
            object_pairs_hook=_unique,
            parse_constant=_reject,
            parse_float=_reject,
        )
    )
    data.snapshot()
    return data


async def _record(data):
    from app.db import SessionLocal
    from app.services.google_spend import save

    async with SessionLocal.begin() as db:
        return await save(db, data)


def main(argv=None, stream=None):
    args = list(sys.argv[1:] if argv is None else argv)
    if args not in ([], ["--apply"]):
        print("Usage: record_google_report [--apply] < JSON", file=sys.stderr)
        return 2
    try:
        source = sys.stdin.buffer if stream is None else stream
        if source.isatty():
            raise ValueError
        data = _validate(source)
    except (ValueError, OverflowError, TypeError, RecursionError):
        print("Rejected. Check native aggregate evidence.", file=sys.stderr)
        return 2
    except Exception:
        print("Unable to validate Google report.", file=sys.stderr)
        return 1
    status = "dry_run"
    if args:
        try:
            status = "saved" if asyncio.run(_record(data)) else "unchanged"
        except Exception:
            print("Save unconfirmed. Check reporting status before retrying.", file=sys.stderr)
            return 1
    print(json.dumps({"status": status}))
    return 0


if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    logging.disable(logging.CRITICAL)
    raise SystemExit(main())
