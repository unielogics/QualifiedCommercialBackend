"""Verify plain, customer-originated social webhooks and discard the content locally.

Only the configured Page, Instagram professional account or YCloud WABA is in
scope. An authenticated sender is not proof of file ownership or consent.
"""

import hmac
import json
import re
import unicodedata
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from app.services.ai import concierge_progress as program
from app.services.concierge import social_guidance
from app.services.concierge.channels import BUSINESS_LINE

_MAX_BYTES = 64 * 1024
_MAX_MESSAGES = 32
_FRESH = timedelta(minutes=5)
_SKEW = timedelta(seconds=15)
_DIGITS = re.compile(r"[1-9][0-9]{0,19}")
_MESSAGE_ID = re.compile(r"[a-zA-Z0-9_./$+=:-]{1,512}")
_STORY_URL = re.compile(
    r"https://(?:[a-zA-Z0-9-]{1,63}\.){0,6}(?:cdninstagram\.com|fbcdn\.net|lookaside\.fbsbx\.com)"
    r"/[A-Za-z0-9_~.!$&'()*+,;=:@%/?-]{1,3900}"
)
_ECHO = object()
_OWN_ECHO = object()
_INVALID_EVENT = (AttributeError, KeyError, TypeError, ValueError, OverflowError, OSError)
_SPANISH = {
    "estado",
    "como va mi solicitud",
    "siguiente",
    "que falta",
    "que sigue",
    "que necesito",
    "continuar",
    "reanudar",
    "retomar",
    "llamame",
    "llamenme",
    "llameme",
    "quiero una llamada",
    "por favor llameme",
    "me pueden llamar",
    "me puede llamar",
    "pueden llamarme",
    "puede llamarme",
    "alto",
    "baja",
    "basta",
    "cancelar",
    "cancela",
    "cancele",
    "cancelen",
}

# Additional whole requests for native DMs. Matching only a complete sentence
# keeps private details, quoted text and mixed requests out of automation.
_META_REQUESTS = {
    ("status", "en"): (
        "how is my application going",
        "can i check my status",
        "what's my application status",
        "any updates on my application",
    ),
    ("status", "es"): (
        "en que va mi solicitud",
        "cual es el estado de mi solicitud",
        "hay novedades sobre mi solicitud",
        "como va mi aplicacion",
    ),
    ("next", "en"): (
        "what should i do next",
        "what do i need to do next",
        "what's my next step",
        "what's missing from my application",
        "what do i still need to do",
    ),
    ("next", "es"): (
        "cual es el siguiente paso",
        "cual es mi proximo paso",
        "que falta en mi solicitud",
        "que mas necesito para terminar mi solicitud",
    ),
    ("resume", "en"): (
        "how do i resume my application",
        "i want to continue my application",
        "can i pick up where i left off",
        "can you send me the link to resume",
    ),
    ("resume", "es"): (
        "como retomo mi solicitud",
        "quiero continuar mi solicitud",
        "como puedo seguir con mi solicitud",
        "quiero retomar mi solicitud",
    ),
    ("callback", "en"): (
        "could you give me a call",
        "i'd like a call",
        "can someone give me a call",
        "can you call me back",
        "could someone call me please",
    ),
    ("callback", "es"): (
        "me puedes llamar",
        "me pueden llamar por favor",
        "me podrian llamar",
        "quiero que me llamen",
        "puedes llamarme",
        "podrias llamarme",
    ),
    ("handoff", "es"): (
        "persona",
        "quiero hablar con una persona",
        "quiero hablar con alguien",
        "puedo hablar con alguien del equipo",
        "me comunicas con un asesor",
    ),
    ("stop", "en"): (
        "don't dm me",
        "do not dm me",
        "please don't dm me",
        "please do not dm me",
        "don't dm me again",
        "no more dms",
        "please leave me off your list",
        "don't write to me",
        "please don't write to me",
        "no more messages",
        "please don't write to me again",
        "i don't want any more messages",
    ),
    ("stop", "es"): (
        "ya no quiero mensajes",
        "no mas mensajes por favor",
        "ya no me escribas",
        "no vuelvas a escribirme",
        "no quiero que me escriban",
        "sacame de la lista",
        "no mas dm",
        "no mas dms",
        "no me mandes mas dm",
    ),
}
_META_LOOKUP = {text: code for code, phrases in _META_REQUESTS.items() for text in phrases}


@dataclass(frozen=True, repr=False, slots=True)
class Signal:
    channel: str
    actor: str
    reference: str
    occurred: datetime
    intent: str
    locale: str = "en"
    pair: str = ""
    exact_guide_request: bool = False


def _require(condition):
    if not condition:
        raise ValueError


def _unique(pairs):
    obj = dict(pairs)
    _require(len(obj) == len(pairs))
    return obj


def _invalid_number(_):
    raise ValueError


def _shape(obj, required, optional=()):
    _require(type(obj) is dict and required <= obj.keys() <= required.union(optional))


def _verify(channel, raw, signature, secret, now):
    # Both providers sign the exact bytes, not parsed or re-encoded JSON.
    if channel == "whatsapp":
        match = re.fullmatch(r"t=([1-9][0-9]{9}), *s=([0-9a-fA-F]{64})", signature)
        _require(match)
        stamp, supplied = match.groups()
        signed = datetime.fromtimestamp(int(stamp), UTC)
        _require(abs(now - signed) <= _FRESH)
        payload = stamp.encode("ascii") + b"." + raw
    else:
        match = re.fullmatch(r"sha256=([0-9a-fA-F]{64})", signature)
        _require(match)
        supplied = match[1]
        payload = raw
    _require(hmac.compare_digest(hmac.digest(secret, payload, "sha256"), bytes.fromhex(supplied)))


def _millis(value):
    _require(type(value) is int and 10**12 <= value < 10**13)
    return datetime.fromtimestamp(value // 1000, UTC) + timedelta(milliseconds=value % 1000)


def _iso(value):
    _require(
        re.fullmatch(
            r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}"
            r"(?:\.[0-9]{1,9})?(?:Z|[+-](?:[01][0-9]|2[0-3]):[0-5][0-9])",
            value,
        )
    )
    return datetime.fromisoformat(value).astimezone(UTC)


def _story_reply(channel, message):
    # Only the actual text of a user reply is actionable. Story metadata
    # proves neither identity nor consent. Never dereference or retain its URL.
    _require(channel == "instagram")
    flags = {"is_echo", "is_deleted", "is_self", "is_unsupported"}
    _shape(message, {"text", "mid", "reply_to"}, flags | {"attachments"})
    _require(all(message.get(key, False) is False for key in flags))
    _shape(message["reply_to"], {"story"})
    story = message["reply_to"]["story"]
    _shape(story, {"id", "url"})
    _require(_DIGITS.fullmatch(story["id"]))
    _require(len(story["url"]) <= 4096 and _STORY_URL.fullmatch(story["url"]))


def _meta(data, channel, asset):
    # Envelope, asset and batch limits are mandatory for the whole delivery.
    _shape(data, {"object", "entry"})
    _require(data["object"] == ("page" if channel == "messenger" else "instagram"))
    entries = data["entry"]
    _require(type(entries) is list and 0 < len(entries) <= _MAX_MESSAGES)
    count = 0
    for entry in entries:
        _shape(entry, {"id", "time", "messaging"})
        _require(entry["id"] == asset)
        created = _millis(entry["time"])
        events = entry["messaging"]
        _require(type(events) is list and events)
        count += len(events)
        _require(count <= _MAX_MESSAGES)
        for event in events:
            yield created, event


def _meta_event(event, channel, asset, own_app):
    _shape(event, {"sender", "recipient", "timestamp", "message"})
    _shape(event["sender"], {"id"})
    _shape(event["recipient"], {"id"})
    sender, recipient = event["sender"]["id"], event["recipient"]["id"]
    message = event["message"]
    occurred = _millis(event["timestamp"])
    _require(type(message) is dict)
    if "attachments" in message:
        media = message["attachments"]
        _require(type(media) is list and media and all(type(x) is dict for x in media))
    # Validate the quoted ID structurally only. Never fetch a message or use its
    # identifier for attribution, deduplication, pairing or response authority.
    context = message.get("reply_to")
    quoted = type(context) is dict and "mid" in context
    if quoted:
        _shape(context, {"mid"})
        _require(_MESSAGE_ID.fullmatch(context["mid"]))
    if sender == asset:
        # An outbound echo can only pause work. It never proves human contact.
        optional = {"app_id", "text", "metadata", "attachments"}
        if quoted:
            optional.add("reply_to")
        _shape(message, {"mid", "is_echo"}, optional)
        _require(message["is_echo"] is True)
        _require(_DIGITS.fullmatch(recipient) and recipient != asset)
        _require(all(type(message.get(field, "")) is str for field in ("metadata", "text")))
        marker = _ECHO
        if "app_id" in message:
            app_id = message["app_id"]
            _require(type(app_id) in (str, int) and _DIGITS.fullmatch(str(app_id)))
            if str(app_id) == own_app:
                marker = _OWN_ECHO
        return recipient, message["mid"], occurred, marker, quoted
    _require(recipient == asset and _DIGITS.fullmatch(sender))
    if quoted:
        _shape(message, {"mid", "text", "reply_to"}, {"attachments"})
    elif "reply_to" in message:
        _story_reply(channel, message)
    else:
        _shape(message, {"mid"}, {"text", "attachments"})
    return sender, message["mid"], occurred, message.get("text"), quoted or "attachments" in message


def _whatsapp(data, asset):
    _shape(data, {"id", "type", "apiVersion", "createTime", "whatsappInboundMessage"})
    _require(data["apiVersion"] == "v2" and data["type"] == "whatsapp.inbound_message.received")
    _require(re.fullmatch(r"[A-Za-z0-9._:-]{6,128}", data["id"]))
    message = data["whatsappInboundMessage"]
    _shape(
        message,
        {"id", "wamid", "wabaId", "from", "to", "sendTime", "type", "text"},
        {"customerProfile", "fromUserId", "fromParentUserId", "context"},
    )
    actor = message["from"]
    _require(message["wabaId"] == asset and message["to"] == BUSINESS_LINE)
    _require(re.fullmatch(r"\+1[2-9][0-9]{2}[2-9][0-9]{6}", actor) and actor != BUSINESS_LINE)
    _require(_MESSAGE_ID.fullmatch(message["id"]))
    _require(re.fullmatch(r"wamid\.[a-zA-Z0-9_./+=:-]{1,506}", message["wamid"]))
    if "context" in message:
        context = message["context"]
        _shape(context, {"id", "from"})
        _require(context["from"] == BUSINESS_LINE[1:] and _MESSAGE_ID.fullmatch(context["id"]))
    if "customerProfile" in message:
        profile = message["customerProfile"]
        _shape(profile, set(), {"name", "username"})
        _require(all(type(v) is str for v in profile.values()))
    for name in ("fromUserId", "fromParentUserId"):
        if name in message:
            _require(_MESSAGE_ID.fullmatch(message[name]))
    _require(message["type"] == "text")
    _shape(message["text"], {"body"})
    yield (
        actor,
        message["wamid"],
        _iso(message["sendTime"]),
        _iso(data["createTime"]),
        message["text"]["body"],
    )


def _classify(channel, text, key, *, stop_only=False):
    if text is _ECHO:
        return "takeover", "en", ""
    _require(type(text) is str and 0 < len(text) <= 4096 and text.strip() and "\0" not in text)
    text.encode("utf-8")  # Reject escaped, unpaired surrogates too.
    if (
        not stop_only
        and channel != "whatsapp"
        and (match := re.fullmatch(r"QC ([0-9a-f]{32})", text))
    ):
        pairing = hmac.digest(key, b"pair:" + channel.encode() + b":" + match[1].encode(), "sha256")
        return "pair", "en", pairing.hex()
    intent = program.classify_inbound(text)
    folded = "".join(
        ch for ch in unicodedata.normalize("NFD", text.casefold()) if not unicodedata.combining(ch)
    )
    phrase = " ".join(folded.strip(" \r\n\t¿?¡!.").split())
    locale = "es" if phrase in _SPANISH else "en"
    meta = channel in ("messenger", "instagram")
    if meta and len(text) <= 128 and text.isprintable():
        request = _META_LOOKUP.get(phrase.replace("’", "'"))
        if request and (intent == "handoff" or request[0] == "stop"):
            intent, locale = request
    _require(not stop_only or intent == "stop")
    if intent == "handoff" and (public := social_guidance.classify(text, meta=meta)):
        return *public, ""
    return intent, locale, ""


def decode(
    *,
    channel: str,
    raw: bytes,
    signature: str,
    secret: bytes,
    key: bytes,
    asset: str,
    now: datetime,
    own_app: str = "",
    discovery: bool = False,
) -> tuple[Signal, ...]:
    """Authenticate before decoding. Caller must atomically deduplicate across deliveries."""
    try:
        _require(channel in ("messenger", "instagram", "whatsapp"))
        _require(type(raw) is bytes and 0 < len(raw) <= _MAX_BYTES)
        _require(type(signature) is str and len(signature) <= 128)
        _require(type(secret) is bytes and len(secret) >= 16)
        _require(type(key) is bytes and len(key) >= 32 and secret != key)
        _require(_DIGITS.fullmatch(asset) and now.utcoffset() is not None)
        _require(own_app == "" or _DIGITS.fullmatch(own_app))
        now = now.astimezone(UTC)
        _verify(channel, raw, signature, secret, now)
        data = json.loads(
            raw.decode("utf-8"),
            object_pairs_hook=_unique,
            parse_constant=_invalid_number,
            parse_float=_invalid_number,
        )
        events = _whatsapp(data, asset) if channel == "whatsapp" else _meta(data, channel, asset)
        signals = {}
        own_echoes_only = True
        controls_only = False
        for item in events:
            try:
                if channel == "whatsapp":
                    actor, mid, occurred, created, text = item
                    limited = False
                else:
                    created, event = item
                    actor, mid, occurred, text, limited = _meta_event(
                        event, channel, asset, own_app
                    )
                _require(_MESSAGE_ID.fullmatch(mid))
                _require(
                    occurred <= now + _SKEW
                    and occurred <= created + _SKEW
                    and created <= now + _SKEW
                )
                controls_only |= limited
                if text is _OWN_ECHO:
                    if min(occurred, created) < now - _FRESH:
                        own_echoes_only = False
                    continue
                own_echoes_only = False
                intent, locale, pair = _classify(channel, text, key, stop_only=limited)
                if (
                    discovery is True
                    and channel in ("messenger", "instagram")
                    and not limited
                    and intent == "handoff"
                ):
                    from app.services.concierge import social_discovery

                    if topic := social_discovery.classify(text):
                        intent, locale = topic
            except _INVALID_EVENT:
                if channel == "whatsapp":
                    raise
                # A malformed sibling cannot authorize anything or swallow a
                # separately validated withdrawal or staff takeover.
                controls_only = True
                own_echoes_only = False
                continue
            # A fresh, authenticated retry can carry a much older opt-out.
            if intent != "stop" and min(occurred, created) < now - _FRESH:
                continue
            identity = f"{channel}\0{asset}\0{mid}".encode("ascii")
            ref = hmac.digest(key, identity, "sha256").hex()
            # A reviewer's one-message demonstration has a narrower grant
            # than normal public help. Retain a boolean, never the DM.
            exact = channel == "messenger" and intent == "playbook" and text == "PLAYBOOK"
            signal = Signal(channel, actor, ref, occurred, intent, locale, pair, exact)
            _require(signals.setdefault(ref, signal) == signal)
        # Do not automate any part of a mixed, quoted or unsupported delivery.
        result = tuple(
            signal
            for signal in signals.values()
            if not controls_only or signal.intent in ("stop", "takeover")
        )
        _require(result or own_echoes_only)
        return result
    except (
        AttributeError,
        KeyError,
        TypeError,
        ValueError,
        OverflowError,
        OSError,
        RecursionError,
    ):
        # Do not chain provider-controlled parser errors or retain JSONDecodeError.doc.
        pass
    raise ValueError("invalid social event")
