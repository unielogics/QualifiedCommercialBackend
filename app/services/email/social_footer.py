"""Prepare both alternatives before recording and again at the transport boundary.

Outbox, direct SES and delegated Gmail all pass here. A prepared message is idempotent.
"""

from __future__ import annotations

import re
from html import escape, unescape
from urllib.parse import urlsplit

from app.services.email import design
from app.services.email.design import FACEBOOK_URL, INSTAGRAM_URL

_LINKS = f"Instagram: {INSTAGRAM_URL}\nFacebook: {FACEBOOK_URL}"
_URL = re.compile(r'https://[^\s<>"\']+', re.I)
_FIELD = re.compile(r"^([^:\n]{1,42}):[ \t]+(.+)$")
_CODE = re.compile(r"(?<![\w./-])\d{4,8}(?![\w/-])")
_SECURITY = re.compile(
    r"\b(?:code|pin|passcode|otp|código|contraseña|verification|verificación)\b", re.I
)
_ES = re.compile(
    r"\b(?:su|sus|para|solicitud|código|recibimos|documentos|financiamiento|préstamo|verificación|gracias|cuenta)\b",
    re.I,
)
# Only promote a standalone first-party link to a button. An arbitrary URL in a
# note is never disguised behind a QC action.
_HOSTS = {
    "app.qualifiedcommercial.com",
    "qualifiedcommercial.com",
    "www.qualifiedcommercial.com",
    "api.qualifiedcommercial.com",
    "meet.google.com",
    "zoom.us",
    "wa.me",
}


def _trusted(url: str) -> bool:
    try:
        parts = urlsplit(url)
        return parts.scheme == "https" and parts.netloc.lower() in _HOSTS and "\\" not in url
    except ValueError:
        return False


def _label(url: str, locale: str) -> str:
    es = locale == "es"
    host = urlsplit(url).hostname
    if host == "wa.me":
        return "Escríbanos por WhatsApp" if es else "Chat on WhatsApp"
    if host in {"meet.google.com", "zoom.us"}:
        return "Unirse a la reunión" if es else "Join meeting"
    return "Abrir en Qualified Commercial" if es else "Open in Qualified Commercial"


def _line(value: str, security: bool, locale: str) -> str:
    pieces = []
    pos = 0
    for match in _URL.finditer(value):
        url = match.group().rstrip(".,;!?)")
        if not _trusted(url):
            continue
        pieces.append(escape(value[pos : match.start()]))
        pieces.append(
            f'<a href="{escape(url)}" style="color:#00685f;font-weight:bold;text-decoration:underline">{_label(url, locale)}</a>'
        )
        pos = match.start() + len(url)
    pieces.append(escape(value[pos:]))
    if security and len(pieces) == 1:
        pieces[0] = _CODE.sub(
            r'<strong style="color:#102b43;background:#e8f6f3;display:inline-block;padding:6px 10px;border-radius:6px;font:bold 22px/28px Courier,monospace;letter-spacing:2px" data-qc-otp="1">\g<0></strong>',
            pieces[0],
            count=1,
        )
    return "".join(pieces)


def text_content(text: str, *, locale="en", security=False) -> str:
    """Keep all message copy, distinguish grouped facts, bullets, codes and standalone links."""
    parts: list[str] = []
    copy: list[str] = []
    rows: list[tuple[str, str]] = []

    def flush():
        if copy:
            parts.append(
                '<p style="font:16px/25px Arial,Helvetica,sans-serif;color:#304b5e;margin:0 0 18px;white-space:pre-wrap;overflow-wrap:anywhere">'
                + "<br>".join(copy)
                + "</p>"
            )
            copy.clear()
        if rows:
            parts.append(design.facts(rows))
            rows.clear()

    for block in re.split(r"\n[ \t]*\n+", text.replace("\r\n", "\n").strip()):
        lines = block.strip().splitlines()
        for line in lines:
            label, _, url = line.strip().rpartition(" ")
            if (
                _URL.fullmatch(url)
                and _trusted(url)
                and not url.endswith((".", ",", ")"))
                and (not label or (len(label) < 55 and label.endswith(":")))
            ):
                flush()
                parts.append(design.button(label.rstrip(":").strip() or _label(url, locale), url))
                continue
            field = _FIELD.fullmatch(line)
            if not security and field and len(lines) > 1 and "://" not in line and len(line) < 180:
                if copy:
                    flush()
                rows.append((field[1], field[2].strip()))
                continue
            if rows:
                flush()
            copy.append(_line(line, security, locale))
        flush()
    return "".join(parts)


def _rich_content(html: str) -> tuple[str, str]:
    """Retain approved markup, including its links and any scoped campaign CSS, in one document."""
    body = re.search(r"<body\b[^>]*>(.*)</body\s*>", html, flags=re.I | re.S)
    styles = ""
    if body:
        styles = "".join(
            re.findall(r"<style\b[^>]*>.*?</style\s*>", html[: body.start()], flags=re.I | re.S)
        )
        html = body[1]
    html = re.sub(r'<p data-qc-social-footer="1"[^>]*>.*?</p>', "", html, flags=re.S)
    first = True

    def action(match):
        nonlocal first
        url = unescape(match[1])
        if not _trusted(url):
            return match[0]
        result = design.button(unescape(match[2]), url, secondary=not first)
        first = False
        return result

    # Transactional senders use this pattern for resume and review actions.
    html = re.sub(r'<p><a href="([^"]+)">([^<]+)</a></p>', action, html)

    def fields(match):
        rows = re.findall(r"<li><strong>([^<]+):</strong> ([^<]*)</li>", match[0])
        return design.facts([(unescape(k), unescape(v)) for k, v in rows])

    html = re.sub(r"<ul>(?:<li><strong>[^<]+:</strong> [^<]*</li>)+</ul>", fields, html)
    # Only enhance bare elements. Preserve all formatting on custom HTML content.
    html = html.replace("<p>", '<p style="margin:0 0 18px;line-height:1.55">')
    html = html.replace("<li>", '<li style="margin:0 0 10px;line-height:1.5">')
    html = re.sub(
        r"<a (?=href=[^>]+>)(?![^>]*style=)",
        '<a style="color:#00685f;font-weight:bold;text-decoration:underline" ',
        html,
    )
    return html, styles


def prepare(
    text: str, html: str | None, *, subject: str = "", locale: str = "", social: bool = True
) -> tuple[str, str]:
    text = text or ""
    source = text
    if locale not in {"en", "es"}:
        locale = "es" if _ES.search(subject) or (html and 'lang="es"' in html[:200]) else "en"
    security = bool(
        _SECURITY.search(subject) or (_SECURITY.search(source[:160]) and _CODE.search(source[:200]))
    )
    prepared = bool(
        html
        and design.MARKER in html[:1600]
        and html.lstrip().lower().startswith("<!doctype html>")
    )
    # A deliberately link-free document must also stay link-free in its text alternative.
    social = social and not security and (not prepared or 'data-qc-social-footer="1"' in html)
    # Analyze the original body only, including on a second transport pass.
    for invitation in design._INVITATIONS.values():
        suffix = f"{invitation}\n{_LINKS}"
        if source.endswith(suffix):
            source = source[: -len(suffix)].rstrip()
            break
    if social and _LINKS not in text:
        footer = f"{design._INVITATIONS[locale]}\n{_LINKS}"
        text = f"{text.rstrip()}\n\n{footer}" if text.strip() else footer
    if prepared and html:
        return text, html
    styles = ""
    # Some document reminders supplied their plain text with just <br> separators.
    if (
        html
        and html.strip()
        and html != "<p>" + "<br>".join(escape(line) for line in source.splitlines()) + "</p>"
    ):
        content, styles = _rich_content(html)
    else:
        content = text_content(source, locale=locale, security=security)
    eyebrow = ""
    if security:
        eyebrow = "Acceso seguro" if locale == "es" else "Secure access"
    elif re.search(r"\b(?:appointment|calendar|meeting|booking|cita|reunión)\b", subject, re.I):
        eyebrow = "Agenda" if locale == "es" else "Calendar"
    elif re.search(r"\b(?:payment|statement|pago|pagos)\b", subject, re.I):
        eyebrow = "Su cuenta" if locale == "es" else "Account update"
    elif re.search(r"\b(?:document|documents|file|upload|expediente|documentos)\b", subject, re.I):
        eyebrow = "Su expediente" if locale == "es" else "File update"
    return text, design.render(
        subject,
        content,
        title=None if re.search(r"<h1\b", content, re.I) else "",
        locale=locale,
        eyebrow=eyebrow,
        social=social,
        styles=styles,
    )


def with_social_footer(
    text: str, html: str | None, locale: str = "en", *, subject: str = ""
) -> tuple[str, str]:
    return prepare(text, html, subject=subject, locale=locale)
