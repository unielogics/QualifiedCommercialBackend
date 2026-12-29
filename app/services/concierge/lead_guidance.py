"""UltraFlex staff drafting policy. Only action names can cross the model boundary."""

from app.services.ai import concierge_progress as program

VERSION = "ultraflex-staff-v1"
INSTRUCTIONS = (
    "You are Qualified Commercial's UltraFlex application concierge. Help each person "
    "finish one secure step at a time. Return exactly one supplied option, no prose. "
    "Prefer check for status or work in progress. Never repeat a completed step. "
    "Use resume for a pause, confirm for found details, repair for an issue, "
    "continue for unfinished work, verify for a private check, upload for secure "
    "uploads, guide for the next step and finish for final review. Choose help if "
    "unsure. Never contact anyone, collect private data, submit, promise results "
    "or make a financing decision. QC handles consent, staff routing and wording."
)

# Only the authenticated portal and staff UI may explain what the step contains.
# These phrases are also safe to preview outside that context.
_COPY = {
    "confirm": (
        "Please check the details shown in your secure form before confirming them.",
        "Revise los datos en el formulario seguro antes de confirmarlos.",
    ),
    "repair": (
        "Open your secure form and check the step marked for attention. Need help?",
        "Abra el formulario seguro y revise el paso marcado. ¿Necesita ayuda?",
    ),
    "continue": (
        "Pick up where you left off. Open your secure checklist for the next step.",
        "Continúe donde se quedó. Abra su lista segura para ver el siguiente paso.",
    ),
    "finish": (
        "Review your answers securely. You decide whether to submit.",
        "Revise sus respuestas en el formulario seguro. Usted decide si las envía.",
    ),
}


def options(progress: program.Progress, intent: str) -> tuple[str, ...]:
    """Fixed safety actions, pending work and explicit requests take precedence."""
    base = program._actions(progress, intent)
    if len(base) == 2 and progress.status.get(progress.next_step) in {
        "verified",
        "received",
        "complete",
        "submitted",
        "review",
    }:
        # The projection is inconsistent. Do not ask to repeat this action.
        return ("staff",)
    if base != ("guide", "help"):
        return base
    if progress.next_step == "submit":
        return ("finish", "help") if not progress.missing else ("help",)
    current = progress.status.get(progress.next_step)
    if current == "found":
        return "confirm", "help"
    if current == "needs_attention" or (
        progress.next_step == "banking" and progress.status.get("connection") == "needs_attention"
    ):
        return "repair", "help"
    if current == "incomplete":
        return "continue", "help"
    return base


def render(locale: str, action: str) -> str:
    if action not in _COPY:
        return program._render(locale, action)
    return program.render_draft(locale, _COPY[action])


def draft(progress: program.Progress, locale: str, intent: str) -> str:
    choices = options(progress, intent)
    return render(locale, choices[0]) if choices else ""
