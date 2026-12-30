"""A small bilingual grammar for public Messenger and Instagram replies.

Only the public topic and language select a grammar. No chat text, file details,
recipient identifiers or generated links enter the prompt or the approved set.
"""

import json
from itertools import product

# Each group supplies one phrase. Every combination must work as a sentence.
_PHRASES = {
    ("greeting", "en"): (
        ("How can I help", "How can I help you", "What can I help you with"),
        ("", "today"),
    ),
    ("greeting", "es"): (
        ("¿En qué puedo ayudarte", "¿Cómo puedo ayudarte", "¿En qué te puedo ayudar"),
        ("", "hoy"),
    ),
    ("program", "en"): (
        ("UltraFlex is a", "UltraFlex is our"),
        (
            "business financing program",
            "financing program for small businesses",
            "financing program for businesses",
        ),
    ),
    ("program", "es"): (
        ("UltraFlex es un", "UltraFlex es nuestro"),
        (
            "programa de financiamiento para pequeñas empresas",
            "programa de financiamiento para negocios",
            "programa de financiamiento empresarial",
        ),
    ),
    ("apply", "en"): (
        ("You can start", "You can begin"),
        ("your application", "your UltraFlex application"),
        ("here", "right here", "using this link", "here in our secure form"),
    ),
    ("apply", "es"): (
        ("Puedes iniciar", "Puedes empezar", "Puedes comenzar"),
        ("tu solicitud", "tu solicitud de UltraFlex"),
        ("aquí", "en este enlace", "en nuestro formulario seguro"),
    ),
    ("playbook", "en"): (
        ("Here’s the", "Here's the", "Here is the"),
        ("Funding Playbook", "Qualified Commercial Funding Playbook"),
        ("", "you asked for", "you requested"),
    ),
    ("playbook", "es"): (
        ("Aquí tienes", "Aquí está", "Te comparto"),
        ("el Funding Playbook", "la guía de financiamiento"),
        ("", "que pediste", "que solicitaste"),
    ),
}

_END = {"greeting": "?", "program": ".", "apply": ".", "playbook": "."}
_BODIES = {
    (intent, locale): frozenset(
        " ".join(part for part in parts if part) + _END[intent] for parts in product(*groups)
    )
    for (intent, locale), groups in _PHRASES.items()
}


def instruction(intent: str, locale: str) -> str:
    """Describe the same choices checked at both rendering and dispatch."""
    if type(intent) is not str or type(locale) is not str or (intent, locale) not in _PHRASES:
        return ""
    language = "English" if locale == "en" else "Spanish"
    choices = json.dumps(_PHRASES[intent, locale], ensure_ascii=True)
    return (
        f"Write one friendly {language} sentence for the '{intent}' topic in a QC social chat. "
        "Use the previous topic only to choose natural wording. Select exactly one phrase "
        "from each group in order. Decode JSON escapes, skip empty phrases, join the rest "
        f"with one space and append the punctuation mark '{_END[intent]}'. Return the sentence "
        "as plain text. No quotes, introduction, links, commands, private details, terms, "
        "claims, promises or extra questions. QC supplies identity and any requested link. "
        f"Phrase groups: {choices}"
    )


def _wire(intent: str, locale: str, body: str, returning: bool) -> str:
    es = locale == "es"
    if not returning:
        identity = (
            "Soy el asistente de IA de Qualified Commercial."
            if es
            else "I’m Qualified Commercial’s AI assistant."
        )
        hello = ("¡Hola! " if es else "Hi! ") if intent == "greeting" else ""
        body = f"{hello}{identity} {body}"
    path = "/es" if es else ""
    if intent == "playbook":
        return f"{body} https://www.qualifiedcommercial.com{path}/funding-playbook"
    if intent == "apply":
        return f"{body} https://qualifiedcommercial.com{path}/ultraflex#apply"
    return body


def render(intent: str, locale: str, generated: str, *, returning: bool) -> str:
    """The caller verifies a recent accepted disclosure before setting returning."""
    if (
        type(intent) is not str
        or type(locale) is not str
        or type(generated) is not str
        or type(returning) is not bool
        or generated not in _BODIES.get((intent, locale), ())
    ):
        return ""
    return _wire(intent, locale, generated, returning)


# Revalidate the entire final text independently of the generation path. Never
# trim, case-fold, normalize Unicode or accept a different link at dispatch.
_WIRES = frozenset(
    _wire(intent, locale, body, returning)
    for (intent, locale), bodies in _BODIES.items()
    for body in bodies
    for returning in (True, False)
)


def approved(text: str) -> bool:
    """Check copy only. This grants no permission to send to a recipient."""
    return type(text) is str and text in _WIRES
