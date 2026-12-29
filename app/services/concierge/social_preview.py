"""Owner-only readout of a separate Meta dashboard test receiver.

No network requests, inbox access, arbitrary paths, account lookup, database
access or message delivery. Missing and invalid snapshots disable the tool.
"""

import json
import os
import stat
import time
from datetime import UTC, datetime
from pathlib import Path

from app.services.ai.concierge_progress import Progress
from app.services.concierge import lead_guidance

_FILE = Path("/run/qc-social/preview.json")
_CHANNELS = ("messenger", "instagram")
_MAX_BYTES = 1024
TOOL = {
    "name": "qc_social_preview",
    "description": (
        "Read the Facebook Messenger and Instagram signed dashboard TEST receipts and "
        "fictional UltraFlex draft options. Label the examples fictional. This cannot "
        "read an inbox, sync history or send. Never count samples as leads or deliveries."
    ),
    "inputSchema": {
        "type": "object",
        "properties": {
            "channel": {"type": "string", "enum": ["both", *_CHANNELS], "default": "both"},
            "language": {"type": "string", "enum": ["en", "es"], "default": "en"},
        },
        "additionalProperties": False,
    },
    "annotations": {
        "readOnlyHint": True, "destructiveHint": False,
        "idempotentHint": True, "openWorldHint": False,
    },
}


def _unique(pairs):
    value = dict(pairs)
    if len(value) != len(pairs):
        raise ValueError("duplicate field")
    return value


def receipts():
    """Read only a bounded, atomically replaced aggregate projection."""
    try:
        with open(
            _FILE, "rb", opener=lambda path, flags: os.open(
                path, flags | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
            )
        ) as source:
            info = os.fstat(source.fileno())
            if not stat.S_ISREG(info.st_mode) or not 0 < info.st_size <= _MAX_BYTES:
                return None
            raw = source.read(_MAX_BYTES + 1)
        if len(raw) != info.st_size:
            return None
        data = json.loads(raw.decode("ascii"), object_pairs_hook=_unique)
        if (type(data) is not dict or set(data) != {"version", *_CHANNELS}
                or type(data["version"]) is not int or data["version"] != 1):
            return None
        out = {}
        for channel in _CHANNELS:
            counts = data[channel]
            if type(counts) is not dict or set(counts) != {"sample", "duplicate", "last_new_at"}:
                return None
            total, dup, last = counts["sample"], counts["duplicate"], counts["last_new_at"]
            if not all(type(x) is int and 0 <= x <= 10**7 for x in (total, dup)):
                return None
            if type(last) is not int or (last and not 1_700_000_000 <= last <= time.time() + 5):
                return None
            if not total and (last or dup):
                return None
            out[channel] = {
                "signed_dashboard_samples": total,
                "suppressed_replays": dup,
                "last_new_sample_utc": datetime.fromtimestamp(last, UTC).isoformat() if last else None,
            }
        return out
    except (OSError, ValueError, OverflowError, RecursionError):
        return None


def valid(args):
    return (
        type(args) is dict and not set(args) - {"channel", "language"}
        and args.get("channel", "both") in ("both", *_CHANNELS)
        and args.get("language", "en") in ("en", "es")
    )


def _example(channel, language):
    # These fixtures are independent of the event payload and of any file.
    step, state = ("business", "found") if channel == "messenger" else ("owners", "incomplete")
    progress = Progress(
        stage="application", next_step=step, missing=[step], completed=[], submitted=False,
        review=False, inactive=False, status={step: state},
    )
    return {
        "state": state,
        "language": language,
        "request": "next",
        "options": {key: lead_guidance.render(language, key)
                    for key in lead_guidance.options(progress, "next")},
    }


def preview(counts, args):
    result = {
        "mode": "dashboard_test_only",
        "notice": (
            "Historical signed sample counts, not customer activity or current connectivity. "
            "Drafts are FICTIONAL. Choose the next step for each example or help if unsure. "
            "This tool cannot contact anyone."
        ),
        "channels": {},
    }
    for channel in _CHANNELS:
        if args.get("channel", "both") in ("both", channel):
            item = dict(counts[channel])
            if item["signed_dashboard_samples"]:
                item["fictional_example"] = _example(channel, args.get("language", "en"))
            result["channels"][channel] = item
    return result
