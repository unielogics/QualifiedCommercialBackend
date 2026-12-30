"""Bind each native channel to the reviewed assets and authorized audience.

Pilot authorization is a pair of keyed digests, one actor and one test file.
The operator prepares it outside the request. Never enroll an incoming sender.
"""

import hmac
import re
from dataclasses import dataclass

from app.config import get_settings

_PILOT = re.compile(r"pilot:([a-f0-9]{64}):([a-f0-9]{64})")


@dataclass(frozen=True, repr=False, slots=True)
class Audience:
    sender: str
    file: str
    guide_only: bool = False

    def permits_question(self, signal) -> bool:
        if not self.guide_only:
            return True
        cfg = get_settings()
        return bool(
            signal.channel == "messenger"
            and signal.intent == "playbook"
            and signal.locale == "en"
            and signal.exact_guide_request
            and not cfg.concierge_social_dialogue
            and not cfg.concierge_social_claude
        )

    def permits_sender(self, principal: str) -> bool:
        return self.sender == "" or hmac.compare_digest(self.sender, principal)

    def permits_file(self, dest, intake_id) -> bool:
        if self.guide_only:
            return False
        if not self.file:
            return True
        if intake_id is None:
            return False
        return hmac.compare_digest(self.file, file_digest(dest, intake_id))


def file_digest(dest, intake_id) -> str:
    payload = f"pilot:{dest.channel}:{dest.own_app}:{dest.page}:{dest.asset}:{intake_id}"
    return hmac.digest(dest.key, payload.encode("ascii"), "sha256").hex()


def audience(dest) -> Audience | None:
    if dest is None or dest.channel not in ("messenger", "instagram"):
        return None
    scope = getattr(get_settings(), f"concierge_social_{dest.channel}_scope", None)
    if not scope:
        return None
    value = scope.get_secret_value()
    prefix = f"{dest.channel}:{dest.own_app}:{dest.page}:{dest.asset}:"
    if not value.startswith(prefix):
        return None
    target = value[len(prefix) :]
    if target == "customers":
        return Audience("", "")
    guide_only = target.startswith("guide-only:")
    if guide_only and dest.channel != "messenger":
        return None
    match = _PILOT.fullmatch(target.removeprefix("guide-only:"))
    return Audience(*match.groups(), guide_only=guide_only) if match else None
