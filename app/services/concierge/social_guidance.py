"""Closed vocabulary and reviewed bilingual replies for QC direct messages.

Classification is local. A match grants no permission to send or open a file.
Only the fixed selector instructions and approved state codes belong in a model request.
"""

import unicodedata
from typing import Literal

from app.services.concierge import lead_guidance

INSTRUCTIONS = (
    "Select one supplied action code for Qualified Commercial's UltraFlex DMs in English "
    "or Spanish. Return the code only. Use only the provided state. Prefer check for status "
    "or work in progress, resume for a pause, and help if uncertain. Never write a message, "
    "ask for private data, quote terms or rates, assess eligibility, promise funding or take "
    "action. QC handles consent, staff handoff and wording."
)

PublicIntent = Literal["program", "playbook", "apply"]
Locale = Literal["en", "es"]
PUBLIC_INTENTS = ("program", "playbook", "apply")
STEP_ACTIONS = (
    "guide",
    "check",
    "resume",
    "help",
    "continue",
    "repair",
    "confirm",
    "finish",
    "upload",
    "verify",
)

# Only whole requests. Never derive an action from a mention, URL, mixed message or private detail.
_QUESTIONS: dict[tuple[PublicIntent, Locale], tuple[str, ...]] = {
    ("program", "en"): (
        "what is ultraflex",
        "what is the ultraflex program",
        "tell me about ultraflex",
        "what programs do you offer",
        "what funding programs do you offer",
        "what programs do you have",
        "what program do you offer",
    ),
    ("program", "es"): (
        "que es ultraflex",
        "que es el programa ultraflex",
        "cuenteme sobre ultraflex",
        "que programas ofrecen",
        "que programas de financiamiento ofrecen",
        "que programas tienen",
        "que programa ofrecen",
    ),
    ("playbook", "en"): (
        "send me the funding playbook",
        "please send me the funding playbook",
        "can you send me the funding playbook",
        "how do i get the funding playbook",
        "where can i find the funding playbook",
        "send me the funding playbook link",
        "can i get the funding playbook",
        "send me the qc funding playbook",
    ),
    ("playbook", "es"): (
        "envieme el funding playbook",
        "enviame el funding playbook",
        "me puede enviar el funding playbook",
        "como obtengo el funding playbook",
        "donde encuentro el funding playbook",
        "envieme el enlace del funding playbook",
        "como puedo obtener el funding playbook",
        "envieme el funding playbook de qc",
    ),
    ("apply", "en"): (
        "how do i apply",
        "how can i apply",
        "where can i apply",
        "send me the application link",
        "how do i apply for ultraflex",
    ),
    ("apply", "es"): (
        "como solicito",
        "como puedo aplicar",
        "donde puedo aplicar",
        "envieme el enlace de la solicitud",
        "como solicito ultraflex",
    ),
}
_LOOKUP = {text: code for code, phrases in _QUESTIONS.items() for text in phrases}
_ACCENTS = str.maketrans("áéíóú", "aeiou")


def classify(text: str) -> tuple[PublicIntent, Locale] | None:
    """Return codes only. Preserve all punctuation inside the request and reject hidden text."""
    if type(text) is not str or not 1 <= len(text) <= 128 or not text.isprintable():
        return None
    phrase = unicodedata.normalize("NFC", text).strip(" ").lower()
    # Standalone campaign keywords are requests for the guide alone.
    if phrase == "playbook":
        return "playbook", "en"
    if phrase in ("guía", "guia"):
        return "playbook", "es"
    phrase = phrase.translate(_ACCENTS)
    if phrase.startswith("¿"):
        phrase = phrase[1:]
    if phrase.endswith(("?", ".", "!")):
        phrase = phrase[:-1]
    return _LOOKUP.get(" ".join(phrase.split()))


def render_public(intent: PublicIntent, locale: Locale) -> str:
    """One clean QC link only for an explicit request for that destination."""
    if intent not in PUBLIC_INTENTS or locale not in ("en", "es"):
        return ""
    es = locale == "es"
    prefix = "/es" if es else ""
    if intent == "program":
        body = (
            "UltraFlex es un programa de financiamiento para negocios. Puedo explicar cómo solicitarlo."
            if es
            else "UltraFlex is a business financing program. I can explain how to apply."
        )
    elif intent == "playbook":
        body = (
            "Aquí tiene el Funding Playbook de Qualified Commercial."
            if es
            else "Here’s the Qualified Commercial Funding Playbook."
        ) + f" https://www.qualifiedcommercial.com{prefix}/funding-playbook"
    else:
        body = (
            "Inicie su solicitud en el formulario seguro."
            if es
            else "Start your application in our secure form."
        ) + f" https://qualifiedcommercial.com{prefix}/ultraflex#apply"
    if es:
        return f"IA de Qualified Commercial. {body} PERSONA para ayuda. STOP para cancelar."
    return f"Qualified Commercial AI. {body} HUMAN for staff. STOP to opt out."


def render_step(locale: Locale, action: str) -> str:
    """Publish only generic portal guidance, never the private reason for a step."""
    if locale not in ("en", "es") or action not in STEP_ACTIONS:
        return ""
    # Private verification and document tasks are explained inside the authenticated form.
    return lead_guidance.render(locale, "guide" if action in ("upload", "verify") else action)
