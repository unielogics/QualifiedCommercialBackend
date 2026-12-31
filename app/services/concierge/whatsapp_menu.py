"""UltraFlex WhatsApp guidance. No messages, addresses or provider code in model input.

The application owns identity, authorization, links and the actual outstanding step.
Claude chooses between allowed *actions*. Content is rendered locally only after a
second authorization check. Menu selections never modify a file or grant consent.
"""

from dataclasses import dataclass, field

from app.services.concierge.scoped_mcp import resume_url

_START = ("working_capital", "expansion", "equipment", "resume", "other")
_PATHS = {
    "working_capital": (
        ("payroll", "inventory", "cash_flow"),
        "Let’s narrow down your working capital needs. What would you cover first?",
        "Hablemos del capital de trabajo. ¿Qué te gustaría cubrir primero?",
    ),
    "expansion": (
        ("location", "hiring", "marketing"),
        "Let’s plan your expansion. What’s the first investment?",
        "Vamos a planear tu expansión. ¿Cuál sería tu primera inversión?",
    ),
    "equipment": (
        ("purchase", "replace", "upgrade"),
        "Let’s focus on equipment. What do you need to do?",
        "Hablemos del equipo que necesitas. ¿Qué quieres hacer?",
    ),
}
_GOALS = {
    "payroll": ("payroll", "la nómina"),
    "inventory": ("inventory", "el inventario"),
    "cash_flow": ("cash flow", "el flujo de caja"),
    "location": ("a new location", "un nuevo local"),
    "hiring": ("hiring", "la contratación"),
    "marketing": ("marketing", "el mercadeo"),
    "purchase": ("buying equipment", "la compra de equipo"),
    "replace": ("replacing equipment", "el reemplazo de equipo"),
    "upgrade": ("upgrading equipment", "la mejora del equipo"),
}
# These prompts point to the secure form. Do not describe received documents,
# balances, verification results or other parties on a shared messaging surface.
_SECTIONS = {
    "contact": ("contact information", "datos de contacto"),
    "business": ("business information", "datos del negocio"),
    "verification": ("verification", "verificación"),
    "pin": ("secure access", "acceso seguro"),
    "banking": ("secure connection", "conexión segura"),
    "applicant": ("applicant information", "datos del solicitante"),
    "owners": ("business ownership", "propietarios"),
    "owner_authorization": ("authorizations", "autorizaciones"),
    "owner_documents": ("secure uploads", "carga segura"),
    "statements": ("secure uploads", "carga segura"),
    "loan": ("funding request", "solicitud de fondos"),
    "email": ("contact verification", "verificación de contacto"),
    "submit": ("final review", "revisión final"),
}
TOPICS = frozenset(_PATHS) | frozenset(_GOALS) | {
    "greeting", "overview", "next", "resume", "apply", "playbook", "banking",
    "documents", "other", "support", "partnership", "more",
}


@dataclass(frozen=True, slots=True)
class Plan:
    topic: str
    locale: str
    step: str
    actions: tuple[str, str]
    binding: str | None = field(repr=False)
    name: str = field(repr=False)

    def model_input(self):
        self.validate()
        return {
            "topic": self.topic,
            "locale": self.locale,
            "step": self.step,
            "actions": self.actions,
        }

    def validate(self):
        if (
            self.topic not in TOPICS or self.locale not in ("en", "es")
            or (self.step != "" and self.step not in _SECTIONS)
            or self.actions != _actions(self.topic, bool(self.step))
            or (self.name and (not self.step or _salutation(self.name) != self.name))
            or (self.topic in _SUPPORT and (self.name or self.step))
        ):
            raise ValueError("Invalid guidance")


_SUPPORT = frozenset({"support", "other", "partnership"})


@dataclass(frozen=True, slots=True)
class Menu:
    locale: str
    body: str = field(repr=False)
    options: tuple[str, ...]


def _salutation(name):
    if not isinstance(name, str) or not 1 < len(name) <= 24 or not name.isalpha():
        return ""
    if not name.isascii() and not all(c.isascii() or c in "áéíóúüñÁÉÍÓÚÜÑ" for c in name):
        return ""
    return name.capitalize()


def plan(context, topic: str, locale: str) -> Plan | None:
    """A verified platform message or phone hit is never itself a file grant."""
    if (
        type(topic) is not str or topic not in TOPICS or locale not in ("en", "es")
        or context.blocked or context.human_hold
    ):
        return None
    linked = context.match == "verified"
    if linked:
        if not (
            context.verified and context.automation and context.whatsapp and context.binding
            and context.next_step in _SECTIONS
            and context.stage in {"started", "verification", "pin", "banking", "application", "inactive"}
        ):
            return None
    elif context.match != "new" or context.binding or context.verified:
        return None
    if linked and topic == "greeting" and context.locale == "es":
        locale = "es"
    scoped = linked and topic not in _SUPPORT
    name = _salutation(context.first_name) if scoped and topic == "greeting" else ""
    step = context.next_step if scoped else ""
    return Plan(topic, locale, step, _actions(topic, scoped), context.binding, name)


def _actions(topic, linked):
    if linked and topic in {"greeting", "apply", "resume", "next"}:
        actions = ("continue", "guide_step")
    elif topic in _GOALS or topic == "overview":
        actions = ("continue" if linked else "begin", "guide")
    elif topic in {"greeting", "more"}:
        actions = ("funding", "project")
    elif topic in _PATHS:
        actions = ("purpose", "priority")
    elif topic in {"support", "other", "partnership"}:
        actions = ("support", "message")
    elif topic == "playbook":
        actions = ("guide", "read")
    else:
        actions = ("secure", "privacy")
    return actions


def render(p: Plan, action: str) -> Menu:
    if not isinstance(p, Plan) or type(action) is not str or action not in p.actions:
        raise ValueError("Unapproved guidance")
    p.validate()
    es = p.locale == "es"
    topic = p.topic
    linked = bool(p.step)
    identity = ("I’m QC’s AI assistant.", "Soy el asistente de IA de QC.")[es]
    name = ", " + p.name if p.name else ""
    hello = (f"Hi{name}, it’s a pleasure to meet you!", f"¡Hola{name}! Un gusto saludarte.")[es]
    path = "/es" if es else ""
    begin = f"https://qualifiedcommercial.com{path}/ultraflex#apply"
    secure = resume_url(p.locale)
    guide = f"https://www.qualifiedcommercial.com{path}/funding-playbook"
    start = "resume" if linked else "apply"

    def menu(text, options, *, intro=False):
        prefix = f"{hello} {identity}" if intro else identity
        return Menu(p.locale, f"{prefix} {text}", options)

    if topic in {"support", "other", "partnership"}:
        text = (
            "For a different question, speak to the team or leave a message here. Keep private details out of chat.",
            "Para otro tema, habla con el equipo o deja un mensaje aquí. Evita compartir datos privados.",
        )[es]
        choices = ("message", "staff") if action == "message" else ("staff", "message")
        return menu(text, choices)
    if linked and topic in {"greeting", "apply", "resume", "next"}:
        section = _SECTIONS[p.step][es]
        text = (
            f"Let’s pick up where you left off. Sign in and go to the {section} step.",
            f"Continuemos con tu solicitud. Inicia sesión y ve a la sección de {section}.",
        )[es]
        if action == "guide_step":
            text = (
                f"Your next step is {section}. Open the secure application to continue.",
                f"El siguiente paso es {section}. Abre la solicitud segura para continuar.",
            )[es]
        return menu(f"{text}\n{secure}", ("more", "staff", "done"), intro=topic == "greeting")
    if topic in {"greeting", "more"}:
        text = (
            "Are you looking for a business loan? Choose what you’d like to fund.",
            "¿Buscas un préstamo para tu negocio? Elige qué quieres financiar.",
        )[es]
        if action == "project":
            text = (
                "Let’s find the right next step for your business loan. What are you planning to fund?",
                "Veamos el siguiente paso para tu préstamo comercial. ¿Qué quieres financiar?",
            )[es]
        return menu(text, _START, intro=topic == "greeting")
    if topic in _PATHS:
        options, en_text, es_text = _PATHS[topic]
        if action == "priority":
            options = (options[1], options[0], options[2])
        return menu(es_text if es else en_text, options + ("more", "staff"))
    if topic in _GOALS or topic == "overview":
        goal = _GOALS[topic][es] if topic in _GOALS else ("your business", "tu negocio")[es]
        text = (
            f"For {goal}, let’s look at the next step. You can open the secure application or review our Funding Playbook first.",
            f"Para {goal}, veamos el siguiente paso. Puedes abrir la solicitud segura o consultar nuestra guía primero.",
        )[es]
        options = (start, "playbook") if action != "guide" else ("playbook", start)
        return menu(text, options + ("more", "staff"))
    if topic == "playbook":
        text = ("Here’s the Funding Playbook you requested.", "Aquí tienes la guía de financiamiento que pediste.")[es]
        options = (start, "more", "staff") if action == "guide" else ("more", start, "staff")
        return menu(f"{text}\n{guide}", options)
    if topic in {"resume", "next", "banking", "documents", "apply"}:
        text = (
            "Open the secure application to continue. Keep documents and verification codes out of chat.",
            "Abre la solicitud segura para continuar. No envíes documentos ni códigos por aquí.",
        )[es]
        if action == "privacy" or topic in {"documents", "banking"}:
            text = (
                "Use only the secure application for documents and account information. Never share passwords.",
                "Usa solo la solicitud segura para documentos y datos de cuentas. Nunca compartas contraseñas.",
            )[es]
        return menu(f"{text}\n{begin if topic == 'apply' else secure}", ("more", "staff", "done"))
    raise ValueError("Unhandled topic")
