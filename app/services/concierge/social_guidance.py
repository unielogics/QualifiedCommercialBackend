"""Closed vocabulary and reviewed bilingual replies for QC direct messages.

Classification is local. A match grants no permission to send or open a file.
Only the fixed selector instructions and approved state codes belong in a model request.
"""

import unicodedata
from typing import Literal

from app.services.concierge import scoped_mcp

INSTRUCTIONS = (
    "Select one supplied action code for Qualified Commercial's UltraFlex DMs in English "
    "or Spanish. Return the code only. Use only the provided state. Prefer check for status "
    "or work in progress, resume for a pause, and help if uncertain. Never write a message, "
    "ask for private data, quote terms or rates, assess eligibility, promise funding or take "
    "action. QC handles consent, staff handoff and wording."
)

PublicIntent = Literal["program", "playbook", "apply", "greeting"]
Locale = Literal["en", "es"]
PUBLIC_INTENTS = ("program", "playbook", "apply", "greeting")


def conversation_topics() -> tuple[str, ...]:
    """Broader topics require verified model access. There is no static fallback."""
    from app.config import get_settings
    from app.services.concierge.social_discovery import TOPICS

    cfg = get_settings()
    if cfg.concierge_social_dialogue and cfg.concierge_social_discovery:
        return PUBLIC_INTENTS + TOPICS
    return PUBLIC_INTENTS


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

# Keep the additional language specific to Messenger and Instagram. A greeting
# grants no access to a file and never asks for consent, contact details or a link.
_META_QUESTIONS: dict[tuple[PublicIntent, Locale], tuple[str, ...]] = {
    ("greeting", "en"): (
        "hello",
        "hi",
        "hey",
        "hi there",
        "hello there",
        "hey there",
        "good morning",
        "good afternoon",
        "good evening",
        "can you help me",
        "i have a question",
        "is anyone there",
    ),
    ("greeting", "es"): (
        "hola",
        "saludos",
        "buenas",
        "buenos dias",
        "buenas tardes",
        "buenas noches",
        "hola buenos dias",
        "hola, buenos dias",
        "me puedes ayudar",
        "me pueden ayudar",
        "tengo una pregunta",
        "hay alguien ahi",
    ),
    ("program", "en"): (
        "how does ultraflex work",
        "an overview please",
        "a quick overview",
        "the ultraflex overview",
        "can you tell me about ultraflex",
        "i want to know more about ultraflex",
        "hi, what is ultraflex",
    ),
    ("program", "es"): (
        "como funciona ultraflex",
        "un resumen por favor",
        "el resumen por favor",
        "un resumen de ultraflex",
        "me puedes explicar que es ultraflex",
        "quiero saber mas sobre ultraflex",
        "hola, ¿que es ultraflex",
    ),
    ("playbook", "en"): (
        "can i get the guide",
        "the guide",
        "the guide please",
        "the guide, please",
        "guide please",
        "can you send me the playbook",
        "please send me the guide",
        "i'd like the funding playbook",
        "playbook please",
        "playbook, please",
    ),
    ("playbook", "es"): (
        "me puedes enviar la guia",
        "la guia",
        "la guia por favor",
        "la guia, por favor",
        "me pueden mandar la guia",
        "enviame la guia",
        "quiero la guia",
        "guia por favor",
        "guia, por favor",
    ),
    ("apply", "en"): (
        "hi, how do i apply",
        "i want to apply",
        "i'd like to apply",
        "can you send me the application link",
        "where do i start my application",
    ),
    ("apply", "es"): (
        "hola, ¿como puedo aplicar",
        "quiero aplicar",
        "quiero iniciar mi solicitud",
        "me puedes enviar el enlace de la solicitud",
        "donde empiezo mi solicitud",
    ),
}
_META_LOOKUP = {text: code for code, phrases in _META_QUESTIONS.items() for text in phrases}


def classify(text: str, *, meta: bool = True) -> tuple[PublicIntent, Locale] | None:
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
    if phrase.startswith("¿") or (meta and phrase.startswith("¡")):
        phrase = phrase[1:]
    if phrase.endswith(("?", ".", "!")):
        phrase = phrase[:-1]
    phrase = " ".join(phrase.split())
    return _LOOKUP.get(phrase) or (_META_LOOKUP.get(phrase.replace("’", "'")) if meta else None)


def render_public(intent: PublicIntent, locale: Locale) -> str:
    """One clean QC link only for an explicit request for that destination."""
    if intent not in PUBLIC_INTENTS or locale not in ("en", "es"):
        return ""
    es = locale == "es"
    prefix = "/es" if es else ""
    if intent == "greeting":
        return (
            "¡Hola! Soy el asistente de IA de Qualified Commercial. ¿En qué puedo ayudarte?"
            if es
            else "Hi! I’m Qualified Commercial’s AI assistant. How can I help?"
        )
    if intent == "program":
        return (
            "UltraFlex es nuestro programa de financiamiento para negocios. "
            "Soy el asistente de IA de Qualified Commercial y puedo explicarte cómo solicitarlo."
            if es
            else "UltraFlex is our business financing program. "
            "I’m Qualified Commercial’s AI assistant, and I can walk you through how to apply."
        )
    if intent == "playbook":
        return (
            "¡Claro! Soy el asistente de IA de Qualified Commercial. Aquí tienes el Funding Playbook."
            if es
            else "I’m Qualified Commercial’s AI assistant. Here’s the Funding Playbook you asked for."
        ) + f" https://www.qualifiedcommercial.com{prefix}/funding-playbook"
    return (
        "Soy el asistente de IA de Qualified Commercial. "
        "Puedes empezar tu solicitud de UltraFlex aquí, en nuestro formulario seguro."
        if es
        else "I’m Qualified Commercial’s AI assistant. "
        "You can start your UltraFlex application here in our secure form."
    ) + f" https://qualifiedcommercial.com{prefix}/ultraflex#apply"


_STEPS = {
    "guide": (
        "Once you sign in, your checklist will show you where to start.",
        "Al iniciar sesión verás una lista con los pasos que te faltan.",
    ),
    "check": (
        "You can see the latest update on your application when you sign in here.",
        "Para ver cómo va tu solicitud, inicia sesión aquí.",
    ),
    "resume": (
        "You can pick up where you left off without starting over. Sign in here to continue.",
        "No tienes que empezar de nuevo. Inicia sesión aquí para retomar tu solicitud.",
    ),
    "help": (
        "If you’re stuck, we can go through the steps together. Keep private details in this secure form.",
        "Podemos ir paso a paso. Para proteger tus datos, escríbelos solo en este formulario seguro.",
    ),
    "continue": (
        "Open your saved application here and look for the first unfinished step.",
        "Abre tu solicitud aquí y busca el primer paso pendiente.",
    ),
    "repair": (
        "Take a look at the step marked for attention in your secure form.",
        "En el formulario seguro verás qué paso necesitas revisar.",
    ),
    "confirm": (
        "Check that the details in your secure form look right before you confirm them.",
        "Antes de confirmar, revisa que los datos del formulario seguro sean correctos.",
    ),
    "finish": (
        "You can review your answers here and decide when to submit.",
        "Aquí puedes revisar tus respuestas y decidir cuándo enviar la solicitud.",
    ),
}


def render_step(locale: Locale, action: str) -> str:
    """Publish only generic portal guidance, never the private reason for a step."""
    if locale not in ("en", "es") or action not in STEP_ACTIONS:
        return ""
    # Keep private tasks indistinguishable in a DM. The portal supplies the specifics.
    instruction = _STEPS["guide" if action in ("upload", "verify") else action]
    es = locale == "es"
    identity = (
        "Soy el asistente de IA de Qualified Commercial."
        if es
        else ("I’m Qualified Commercial’s AI assistant.")
    )
    return f"{identity} {instruction[es]} {scoped_mcp.resume_url(locale)}"
