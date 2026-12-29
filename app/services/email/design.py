"""Shared, fluid email layout. No web fonts, scripts, tracking pixels or recipient-specific images.

Only the trusted interior markup goes into render(). Helpers take plain values, including labels.
The inline layout is complete without the small-screen enhancements in the head.
"""

from __future__ import annotations

from html import escape
from urllib.parse import urlsplit

from app.services.contact_safety import SUPPORT_EMAIL

ASSETS = "https://api.qualifiedcommercial.com/api/v1/public/mail-assets/v1"
INSTAGRAM_URL = "https://www.instagram.com/qualifiedcommercial/"
FACEBOOK_URL = "https://www.facebook.com/profile.php?id=61596339571230"
SUPPORT_URL = f"mailto:{SUPPORT_EMAIL}"
MARKER = 'data-qc-mail="v1"'
_TABLE = 'role="presentation" border="0" cellpadding="0" cellspacing="0"'
_FONT = "Arial,Helvetica,sans-serif"
_WRAP = "overflow-wrap:anywhere;word-break:break-word"
_INVITATIONS = {
    "en": "Follow Qualified Commercial for financing guides and lending updates.",
    "es": "Siga a Qualified Commercial para recibir guías de financiamiento y novedades sobre préstamos.",
}


def support_label(locale: str) -> str:
    return "Contactar con soporte por correo" if locale == "es" else "Email support"


def icon(name: str, size: int, alt: str = "", *, inline=False) -> str:
    display = "inline-block" if inline else "block"
    return (
        f'<img src="{ASSETS}/{name}.png" width="{size}" height="{size}" alt="{escape(alt)}" '
        f'style="display:{display};width:{size}px;height:{size}px;border:0;vertical-align:middle;'
        f'font:11px/14px {_FONT};color:#00685f">'
    )


def social_icons(locale: str) -> str:
    items = ""
    for name, url in (("Instagram", INSTAGRAM_URL), ("Facebook", FACEBOOK_URL)):
        items += (
            f'<td align="center" style="padding:0 3px"><a href="{url}" title="{name}" aria-label="{name}" '
            f'style="display:inline-block;padding:6px;text-decoration:none">{icon(name.lower(), 32, name)}</a></td>'
        )
    return (
        f'<table {_TABLE} data-qc-social-footer="1" width="100%" style="border-top:1px solid #e2eaed">'
        '<tr><td class="qc-pad" style="padding:18px 38px">'
        f'<table {_TABLE} width="100%"><tr>'
        f'<td style="padding-right:12px;font:13px/19px {_FONT};color:#496273">'
        f"{_INVITATIONS.get(locale, _INVITATIONS['en'])}</td>"
        f'<td width="100"><table {_TABLE}><tr>{items}</tr></table></td></tr></table></td></tr></table>'
    )


def paragraph(text: str) -> str:
    value = escape(text).replace("\n", "<br>")
    return f'<p style="margin:0 0 18px;font:16px/25px {_FONT};color:#304b5e;{_WRAP}">{value}</p>'


def section(title: str) -> str:
    return (
        f'<h2 style="font:bold 19px/25px {_FONT};color:#102b43;margin:24px 0 12px;'
        f'{_WRAP}">{escape(title)}</h2>'
    )


def note(text: str) -> str:
    return (
        f'<div style="font:14px/21px {_FONT};color:#526978;{_WRAP};margin:12px 0 8px">'
        f"{escape(text).replace(chr(10), '<br>')}</div>"
    )


def facts(rows: list[tuple[str, str]], *, numeric: bool = False) -> str:
    if not rows:
        return ""
    fields = []
    width = "72%" if numeric else "40%"
    align = "right" if numeric else "left"
    for i, (key, value) in enumerate(rows):
        edge = "border-top:1px solid #dce7ea;" if i else ""
        fields.append(
            f'<tr><td valign="top" width="{width}" style="{edge}padding:12px 6px 12px 15px;'
            f'color:#526978;font:14px/21px {_FONT};{_WRAP}">{escape(str(key))}</td>'
            f'<td valign="top" align="{align}" style="{edge}padding:12px 15px 12px 6px;color:#102b43;'
            f'font:bold 14px/21px {_FONT};{_WRAP}">{escape(str(value)).replace(chr(10), "<br>")}</td></tr>'
        )
    return (
        f'<table {_TABLE} width="100%" bgcolor="#f3f7f9" '
        f'style="table-layout:fixed;border:1px solid #e2eaed;border-radius:10px;margin-bottom:18px">'
        + "".join(fields)
        + "</table>"
    )


def button(label: str, url: str, *, secondary: bool = False) -> str:
    try:
        dest = urlsplit(url)
        valid = (
            dest.scheme == "https" and dest.hostname and not dest.username
        ) or dest.scheme == "mailto"
    except ValueError:
        valid = False
    if not valid or any(ord(c) < 32 for c in url):
        return paragraph(f"{label}  {url}")
    href, title = escape(url), escape(label)
    if secondary:
        return (
            f'<div style="margin:0 0 16px"><a href="{href}" style="display:inline-block;'
            f'color:#00685f;text-decoration:underline;font:bold 15px/22px {_FONT};padding:5px 0">{title}</a></div>'
        )
    chat = dest.hostname == "wa.me"
    glyph = icon("whatsapp", 22, inline=True) + "&nbsp;&nbsp;" if chat else ""
    color = "#08754d" if chat else "#00685f"
    return (
        f'<table {_TABLE} style="max-width:100%;margin:6px 0 16px">'
        f'<tr><td bgcolor="{color}" align="center" style="border-radius:8px;padding:0;'
        f'mso-padding-alt:14px 22px"><a href="{href}" style="display:block;padding:14px 22px;'
        f'font:bold 16px/22px {_FONT};color:#ffffff;text-decoration:none;{_WRAP}">'
        f"{glyph}{title}</a></td></tr></table>"
    )


def legal(address: str, url: str, label: str) -> str:
    return (
        f'<div style="margin-top:22px;padding-top:16px;border-top:1px solid #e2eaed;'
        f'font:13px/20px {_FONT};color:#526978;{_WRAP}">Qualified Commercial<br>{escape(address)}<br>'
        f'<a href="{escape(url)}" style="display:inline-block;padding:6px 0;color:#365768;'
        f'text-decoration:underline">{escape(label)}</a></div>'
    )


def render(
    subject: str,
    content: str,
    *,
    eyebrow: str = "",
    title: str | None = "",
    preheader: str = "",
    locale: str = "en",
    social: bool = True,
    whatsapp: bool = False,
    styles: str = "",
) -> str:
    """One branded document. A title of None preserves an authored headline."""
    locale = "es" if locale == "es" else "en"
    heading = ""
    if eyebrow:
        heading += (
            f'<div style="font:bold 12px/18px {_FONT};letter-spacing:1.6px;'
            f'text-transform:uppercase;color:#00685f;margin:0 0 9px">{escape(eyebrow)}</div>'
        )
    if title is not None:
        title = title or subject.removeprefix("[Qualified Commercial]").strip()
        if title:
            heading += (
                f'<h1 class="qc-heading" style="font:bold 29px/35px {_FONT};letter-spacing:-0.6px;'
                f'color:#102b43;margin:0 0 20px;{_WRAP}">{escape(title)}</h1>'
            )
    teaser = ""
    if preheader:
        teaser = (
            '<div style="display:none;max-height:0;overflow:hidden;opacity:0;mso-hide:all">'
            + escape(preheader[:150])
            + "</div>"
        )
    # Legacy callers may still request the former default contact button.
    if whatsapp:
        content += button(support_label(locale), SUPPORT_URL)
    footer = social_icons(locale) if social else ""
    return f"""<!doctype html>
<html lang="{locale}" {MARKER}><head>
<meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="x-apple-disable-message-reformatting"><title>{escape(subject)}</title>
<style>
@media only screen and (max-width: 540px) {{
.qc-pad {{padding-left:20px!important;padding-right:20px!important}}
.qc-heading {{font-size:24px!important;line-height:30px!important}}
.qc-outer {{padding:12px 8px!important}}
.qc-wordmark {{font-size:17px!important;letter-spacing:-0.4px!important}}
}}
</style>{styles}</head>
<body style="margin:0;padding:0;background-color:#edf2f5;font-family:{_FONT};-webkit-text-size-adjust:100%">
{teaser}
<table {_TABLE} bgcolor="#edf2f5" width="100%" style="width:100%;table-layout:fixed">
<tr><td class="qc-outer" align="center" style="padding:32px 12px">
<!--[if mso]><table {_TABLE} width="624"><tr><td><![endif]-->
<table {_TABLE} width="100%" bgcolor="#ffffff" style="max-width:624px;table-layout:fixed;border-radius:16px;text-align:left;border-collapse:separate">
<tr><td class="qc-pad" bgcolor="#102b43" style="border-radius:16px 16px 0 0;padding:20px 40px;border-bottom:3px solid #20b9ac">
<table {_TABLE}><tr><td width="54">{icon("qc-light", 42)}</td>
<td class="qc-wordmark" style="color:#ffffff;font:bold 21px/25px {_FONT};letter-spacing:-0.55px">Qualified <span style="color:#7ee8d9">Commercial</span></td></tr></table>
</td></tr>
<tr><td class="qc-pad" style="text-align:left;padding:32px 40px 22px;font:16px/25px {_FONT};color:#304b5e;{_WRAP}">
{heading}{content}
</td></tr>
{f"<tr><td>{footer}</td></tr>" if footer else ""}
</table>
<!--[if mso]></td></tr></table><![endif]-->
</td></tr></table>
</body></html>"""
