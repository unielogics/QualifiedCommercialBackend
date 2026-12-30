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
    ("new_follower", "en"): (
        ("Thanks for following us!", "Thanks for the follow!"),
        (
            "What brought you to QC",
            "What are you working on in your business",
            "What caught your eye",
        ),
    ),
    ("new_follower", "es"): (
        ("¡Gracias por seguirnos!", "¡Gracias por sumarte!"),
        (
            "¿Qué te trajo a QC",
            "¿En qué estás trabajando en tu negocio",
            "¿Qué te llamó la atención",
        ),
    ),
    ("goals", "en"): (
        ("", "Happy to talk it through."),
        ("What would you like to change in your business", "What would help most right now"),
    ),
    ("goals", "es"): (
        ("", "Con gusto lo vemos juntos."),
        ("¿Qué te gustaría cambiar en tu negocio", "¿Qué te ayudaría más en este momento"),
    ),
    ("startup", "en"): (
        ("Starting a business is a big step.", "Glad you reached out."),
        ("What are you getting ready to launch", "Are you planning your launch or already open"),
    ),
    ("startup", "es"): (
        ("Emprender es un gran paso.", "Me alegra que nos escribas."),
        ("¿Qué negocio tienes en mente", "¿Estás preparando el lanzamiento o ya abriste"),
    ),
    ("expansion", "en"): (
        ("", "Let's talk about that expansion."),
        ("What would growing look like for you", "Are you adding space, equipment or inventory"),
    ),
    ("expansion", "es"): (
        ("", "Hablemos de esa expansión."),
        ("¿Cómo te gustaría crecer", "¿Buscas más espacio, equipo o inventario"),
    ),
    ("equipment", "en"): (
        ("", "Let's start with the equipment."),
        (
            "Are you replacing equipment or adding capacity",
            "What would the new equipment let you do",
        ),
    ),
    ("equipment", "es"): (
        ("", "Empecemos por el equipo."),
        (
            "¿Quieres reemplazar equipo o ampliar tu capacidad",
            "¿Qué te permitiría hacer el nuevo equipo",
        ),
    ),
    ("inventory", "en"): (
        ("", "Let's start with inventory."),
        (
            "Are you restocking or adding new products",
            "Is this for regular orders or a busier season",
        ),
    ),
    ("inventory", "es"): (
        ("", "Empecemos por el inventario."),
        (
            "¿Quieres reponer mercancía o agregar productos",
            "¿Es para pedidos habituales o para la temporada alta",
        ),
    ),
    ("partnership", "en"): (
        ("Thanks for thinking of QC.", "Glad you reached out."),
        (
            "What kind of collaboration do you have in mind",
            "Are you exploring referrals or another way to work together",
        ),
    ),
    ("partnership", "es"): (
        ("Gracias por pensar en QC.", "Me alegra que nos escribas."),
        (
            "¿Qué tipo de colaboración tienes en mente",
            "¿Te interesan las referencias u otra forma de colaborar",
        ),
    ),
    ("explore", "en"): (
        ("It's fine to just explore.", "Happy to help you look around."),
        ("Would you like a quick overview of UltraFlex or our guide", "What are you curious about"),
    ),
    ("explore", "es"): (
        ("Puedes explorar con calma.", "Con gusto te oriento."),
        ("¿Prefieres un resumen de UltraFlex o nuestra guía", "¿Qué te gustaría saber"),
    ),
    ("thanks", "en"): (
        ("You're welcome!", "Happy to help!"),
        ("I'm here if you need anything else", "Thanks for stopping by"),
    ),
    ("thanks", "es"): (
        ("¡De nada!", "¡Con gusto!"),
        ("Aquí estoy si necesitas algo más", "Gracias por pasar por aquí"),
    ),
}

_END = {
    topic: "." if topic in ("program", "apply", "playbook", "thanks") else "?"
    for topic, _ in _PHRASES
}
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
        f"Compose one friendly {language} reply about '{intent}' as QC's AI assistant. "
        "Understand the business goal before offering anything. Use the previous topic to "
        "pick the next useful question. Don't push a sale or repeat an introduction. "
        "For thanks, close warmly. Select exactly one phrase "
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
