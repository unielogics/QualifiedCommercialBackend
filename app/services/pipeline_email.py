"""Client follow-ups for saved website inquiries. Rendering does not send or track mail."""

from __future__ import annotations

import re
from html import escape
from typing import NamedTuple
from urllib.parse import quote, urlsplit

from app.services.contact_safety import SUPPORT_EMAIL, is_retired_phone
from app.services.email import design
from app.services.messaging import outbox


class _Copy(NamedTuple):
    subject: str
    heading: str
    introduction: str
    prompt: str


_EN = {
    "working_capital": (
        _Copy(
            "We received your working capital request",
            "What would the funds cover?",
            "Thanks for asking us to review your working capital needs. We saved your request. "
            "A little context will help us understand what you have in mind.",
            "What would you pay for first? A short reply like “We’re buying inventory for our busy season” is enough.",
        ),
        _Copy(
            "A timing question about your working capital request",
            "When would extra cash help?",
            "Paying a supplier before a customer pays you can leave a gap. Whether that happens "
            "once or every month makes a difference when we discuss your options.",
            "Is there a particular date you’re planning around, or does the need come up regularly?",
        ),
        _Copy(
            "One last check-in about working capital",
            "Is this still a priority?",
            "This is our last reminder about your working capital request. If your plans have "
            "changed, you can leave it here.",
            "If you’d still like to talk, what’s the first question you’d like us to address?",
        ),
    ),
    "playbook_signup": (
        _Copy(
            "Your Funding Playbook progress is saved",
            "Pick up where you left off",
            "You’ve started your Funding Playbook. You can come back to the same plan without "
            "starting over.",
            "Having trouble getting back in? Tell us which step you reached and we’ll help you find your way back.",
        ),
        _Copy(
            "A way to keep working on your Funding Playbook",
            "Missing a document?",
            "If you don’t have your bank records handy, you can choose to add them later. "
            "Your suggestions may be less specific until you add those records.",
            "Which part would you like help with, the banking step or the tax return section?",
        ),
        _Copy(
            "One last reminder about your saved Funding Playbook",
            "Would a walkthrough help?",
            "We’re wrapping up these reminders about your saved plan. If now isn’t a good time, "
            "there’s nothing you need to do.",
            "Prefer to work through a step together? Reply with the name of the section where you got stuck.",
        ),
    ),
    "playbook_completed": (
        _Copy(
            "A first look at your Funding Playbook",
            "Start with one next step",
            "Your Funding Playbook brings your information and suggested next steps together. "
            "Start by checking that the figures reflect your business today.",
            "Which part of your plan would you like to go over with us first?",
        ),
        _Copy(
            "A question to bring to your accountant",
            "Does your plan reflect a typical year?",
            "A large one-time expense or a seasonal sales spike can make a year look unusual. "
            "Ask your accountant how that affects the figures in your Funding Playbook.",
            "If a term in your plan is unfamiliar, send us just the name of the term and we can explain it.",
        ),
        _Copy(
            "One last check-in about your Funding Playbook",
            "What comes next for your business?",
            "This is our final reminder about the plan you completed. If you have what you need, "
            "there’s no need to reply.",
            "If you’re weighing a next step, tell us whether you’d like to discuss the plan or ask about applying for funding.",
        ),
    ),
}

_ES = {
    "working_capital": (
        _Copy(
            "Recibimos su solicitud de revisión de capital de trabajo",
            "¿En qué usaría los fondos?",
            "Gracias por pedirnos que revisemos sus necesidades de capital de trabajo. "
            "Guardamos su solicitud y nos gustaría conocer un poco más sobre sus planes.",
            "¿Qué pagaría primero? Basta con una frase como «Queremos comprar inventario para la temporada alta».",
        ),
        _Copy(
            "Una pregunta sobre los plazos de su solicitud",
            "¿Cuándo necesitaría el capital?",
            "A veces hay que pagar a un proveedor antes de cobrarle a un cliente. Para hablar "
            "de sus opciones, nos ayuda saber si eso ocurre una sola vez o cada mes.",
            "¿Tiene una fecha en mente o necesita esos fondos con cierta frecuencia?",
        ),
        _Copy(
            "Un último mensaje sobre su solicitud de capital de trabajo",
            "¿Sigue siendo una prioridad?",
            "Este es nuestro último recordatorio sobre su solicitud de capital de trabajo. "
            "Si sus planes cambiaron, no tiene que hacer nada.",
            "Si todavía le interesa conversar, ¿qué pregunta le gustaría que abordáramos primero?",
        ),
    ),
    "playbook_signup": (
        _Copy(
            "Guardamos su avance en el Funding Playbook",
            "Continúe donde se quedó",
            "Ya empezó su plan de financiamiento. Puede retomarlo sin tener que volver a empezar.",
            "¿Tiene problemas para entrar? Díganos en qué paso se quedó para ayudarle a retomar su plan.",
        ),
        _Copy(
            "Cómo seguir con su plan de financiamiento",
            "¿Le falta algún documento?",
            "Si no tiene sus registros bancarios a mano, puede elegir agregarlos más adelante. "
            "Hasta entonces, las sugerencias de su plan podrían ser menos específicas.",
            "¿En qué sección le vendría bien nuestra ayuda, en la de información bancaria o en la de la declaración de impuestos?",
        ),
        _Copy(
            "Último recordatorio sobre su plan guardado",
            "¿Le gustaría que le guiáramos?",
            "Con este mensaje terminan los recordatorios sobre su plan guardado. "
            "Si ahora no es un buen momento, no tiene que hacer nada.",
            "Si prefiere que revisemos un paso juntos, responda con el nombre de la sección que le resultó difícil.",
        ),
    ),
    "playbook_completed": (
        _Copy(
            "Un primer vistazo a su Funding Playbook",
            "Elija su próximo paso",
            "Su plan reúne la información de su negocio y los próximos pasos sugeridos. "
            "Primero, compruebe si las cifras reflejan la situación actual de su negocio.",
            "¿Qué parte de su plan le gustaría revisar primero con nosotros?",
        ),
        _Copy(
            "Una pregunta para su contador",
            "¿Su plan refleja un año típico?",
            "Un gasto extraordinario o un aumento de ventas en temporada alta puede cambiar "
            "el resultado del año. Pregúntele a su contador cómo influye eso en las cifras de su plan.",
            "Si tiene dudas sobre algún término, envíenos solo el nombre del término y se lo explicamos.",
        ),
        _Copy(
            "Un último mensaje sobre su Funding Playbook",
            "¿Qué sigue para su negocio?",
            "Este es nuestro último recordatorio sobre el plan que completó. "
            "Si ya tiene lo que necesita, no hace falta que responda.",
            "Si está pensando en el siguiente paso, díganos si prefiere hablar de su plan o consultar cómo solicitar financiamiento.",
        ),
    ),
}


def _line(value: str, limit: int) -> str:
    if (
        not isinstance(value, str)
        or not value.strip()
        or len(value) > limit
        or not value.isprintable()
    ):
        raise ValueError("Invalid email field")
    return value.strip()


def _mailbox(value: str) -> str:
    value = _line(value, 254)
    if not re.fullmatch(r"[a-zA-Z0-9_+.'%-]+@[a-zA-Z0-9-]+(?:\.[a-zA-Z0-9-]+)+", value):
        raise ValueError("A single email address is required")
    return value


def _https(value: str):
    # Validate before parsing. urlsplit silently drops certain control characters.
    if not re.fullmatch(r"https://[A-Za-z0-9.-]+/[A-Za-z0-9._~/?%&=+,-]+", value):
        raise ValueError("Invalid email link")
    if re.search(r"%(?:0[ad]|00|25(?:0[ad]|00))", value, re.I):
        raise ValueError("Invalid email link")
    return urlsplit(value)


def compose(
    *,
    kind: str,
    step: int,
    locale: str,
    file_label: str,
    reference: str,
    whatsapp_url: str | None,
    reply_to: str,
    stop_url: str,
    address: str,
    to_email: str,
) -> outbox.Draft:
    """Build both email alternatives from the same client-safe copy and public reference."""
    if kind not in _EN or type(step) is not int or not 1 <= step <= 3 or locale not in ("en", "es"):
        raise ValueError("Unknown follow-up template")
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9-]{0,23}", reference):
        raise ValueError("A short public file reference is required")
    file_label = _line(file_label, 180)
    if re.search(
        r"(?:https?://|www\.|@|\b[a-f0-9]{8}-(?:[a-f0-9]{4}-){3}[a-f0-9]{12}\b)", file_label, re.I
    ):
        raise ValueError("Use a public file label")
    address = _line(" ".join(address.splitlines()), 400)
    to_email, reply_to = _mailbox(to_email), _mailbox(reply_to)
    chat_url = None
    if whatsapp_url:
        chat = _https(whatsapp_url)
        if chat.hostname != "wa.me" or not re.fullmatch(r"/[1-9][0-9]{6,14}/?", chat.path):
            raise ValueError("Expected a WhatsApp contact link")
        number = chat.path.strip("/")
        if not is_retired_phone(number):
            # Never forward prefilled subjects, references or applicant details.
            chat_url = f"https://wa.me/{number}"
    stop = _https(stop_url)
    token = re.fullmatch(r"token=([a-zA-Z0-9._~-]+)", stop.query)
    if not token:
        raise ValueError("Expected a signed unsubscribe link")

    es = locale == "es"
    copy = (_ES if es else _EN)[kind][step - 1]
    subject = f"{copy.subject} · {reference}"
    product = "Funding Playbook"
    if kind == "working_capital":
        product = "Capital de trabajo" if es else "Working capital"
    email_cta = "Responder por correo" if es else "Reply by email"
    contact_cta = design.support_label(locale)
    if chat_url:
        contact_cta = "Escríbanos por WhatsApp" if es else "Message us on WhatsApp"
    show_reply = bool(chat_url) or reply_to.casefold() != SUPPORT_EMAIL
    privacy = (
        "Por su seguridad, use solo el portal seguro para enviar documentos o datos bancarios. Nunca comparta contraseñas ni códigos."
        if es
        else "For your privacy, use only the secure portal for documents or bank details. Never share passwords or codes."
    )
    opt_out = (
        "Dejar de recibir estos correos de seguimiento" if es else "Stop these follow-up emails"
    )
    reference_line = ("Referencia" if es else "Reference") + " " + reference
    mailto = f"mailto:{quote(reply_to, safe='@')}"
    plain = "\n\n".join(
        part
        for part in (
            f"Qualified Commercial · {product}",
            copy.heading,
            copy.introduction,
            copy.prompt,
            f"{contact_cta}\n{chat_url or SUPPORT_EMAIL}",
            f"{email_cta}\n{reply_to}" if show_reply else "",
            privacy,
            f"{file_label}\n{reference_line}",
            f"Qualified Commercial\n{address}",
            f"{opt_out}\n{stop_url}",
        )
        if part
    )

    content = (
        design.paragraph(copy.introduction)
        + '<div style="margin:0 0 24px;padding:16px 18px;border-left:4px solid #008075;'
        + 'background-color:#edf8f6;color:#143d41;font:16px/24px Arial,Helvetica,sans-serif">'
        + escape(copy.prompt)
        + "</div>"
        + design.button(contact_cta, chat_url or design.SUPPORT_URL)
        + (design.button(email_cta, mailto, secondary=True) if show_reply else "")
        + design.facts(
            [
                ("Expediente" if es else "File", file_label),
                ("Referencia" if es else "Reference", reference),
            ]
        )
        + design.note(privacy)
        + design.legal(address, stop_url, opt_out)
    )
    html = design.render(
        subject,
        content,
        locale=locale,
        title=copy.heading,
        eyebrow=product,
        preheader=copy.introduction,
        social=False,
    )
    return outbox.Draft(
        to=to_email,
        from_name="Qualified Commercial",
        reply_to=reply_to,
        subject=subject,
        body_text=plain,
        body_html=html,
        artifact_locale=locale,
        secrets=(token.group(1),),
        headers={
            "List-Unsubscribe": f"<{stop_url}>",
            "List-Unsubscribe-Post": "List-Unsubscribe=One-Click",
        },
    )
