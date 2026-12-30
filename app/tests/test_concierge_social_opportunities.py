"""Explicit bilingual discovery through the real signed path with fictional transports."""

import json
from itertools import product

import pytest
from sqlalchemy import select

from app.models.concierge import SocialReceipt
from app.services.concierge import social_dialogue as dialogue_copy
from app.services.concierge import social_discovery as topics
from app.services.concierge import social_guidance
from app.tests.test_concierge_social_dialogue import (
    _ANSWERS,
    database,  # noqa: F401
    room,  # noqa: F401
    staged_app,  # noqa: F401
    system,  # noqa: F401
)
from app.tests.test_concierge_social_dialogue import (
    dialogue as dialogue,
)

_TURNS = {
    "en": (
        ("I just followed you", "new_follower", "Thanks for the follow! What brought you to QC?"),
        ("We are expanding", "expansion", "Are you adding space, equipment or inventory?"),
        ("I need equipment", "equipment", "What would the new equipment let you do?"),
        ("Thanks", "thanks", "Happy to help! Thanks for stopping by."),
    ),
    "es": (
        ("Acabo de seguirlos", "new_follower", "¡Gracias por seguirnos! ¿Qué te trajo a QC?"),
        ("Estamos creciendo", "expansion", "¿Buscas más espacio, equipo o inventario?"),
        ("Necesito equipo", "equipment", "¿Qué te permitiría hacer el nuevo equipo?"),
        ("Gracias", "thanks", "¡Con gusto! Gracias por pasar por aquí."),
    ),
}


@pytest.mark.parametrize(
    "language,overview,guide",
    [
        ("en", "A quick overview", "The guide, please"),
        ("es", "Un resumen de UltraFlex", "La guía, por favor"),
    ],
)
def test_explicit_followup_controls_the_destination(language, overview, guide):
    assert social_guidance.classify(overview) == ("program", language)
    assert social_guidance.classify(guide) == ("playbook", language)
    assert "http" not in social_guidance.render_public("program", language)
    assert social_guidance.classify("yes") is None
    assert not social_guidance.classify(guide + " and funding terms")


@pytest.mark.parametrize("channel", ["messenger", "instagram"])
@pytest.mark.parametrize("language", ["en", "es"])
async def test_welcome_to_business_goal_without_a_pitch(
    dialogue, monkeypatch, channel, language, caplog
):
    x = dialogue
    monkeypatch.setattr(x.cfg, "concierge_social_discovery", True)
    previous = ""
    turns = _TURNS[language]
    for idx, (question, topic, answer) in enumerate(turns):
        monkeypatch.setitem(_ANSWERS[language], topic, answer)
        for _ in range(2):
            assert await x.incoming(question, str(idx), channel) == 200
        assert len(x.sent) == len(x.prompts) == idx + 1
        assert x.sent[-1].endswith(answer)
        assert ("Qualified Commercial" in x.sent[-1]) == (idx == 0)
        assert x.prompts[-1] == {"language": language, "topic": topic, "previous_topic": previous}
        previous = topic
    assert "http" not in str(x.sent)
    async with x.factory() as db:
        rows = (await db.scalars(select(SocialReceipt))).all()
        assert all(row.state == "accepted" and not row.intake_id for row in rows)
        recorded = caplog.text + str([vars(row) for row in rows]) + str(x.prompts)
        assert all(raw not in recorded and response not in recorded for raw, _, response in turns)


@pytest.mark.parametrize(
    "case", ["off", "no_model", "no_dialogue", "staff", "stop", "credit", "model"]
)
async def test_discovery_is_optional_and_never_uses_an_unapproved_fallback(
    dialogue, monkeypatch, case
):
    x = dialogue
    monkeypatch.setattr(x.cfg, "concierge_social_discovery", case != "off")
    monkeypatch.setitem(_ANSWERS["en"], "new_follower", _TURNS["en"][0][2])
    if case == "no_model":
        x.cfg.concierge_social_claude = False
    elif case == "no_dialogue":
        x.cfg.concierge_social_dialogue = False
    elif case == "credit":
        x.cfg.concierge_claude_max_only_until = None
    else:
        x.fail = case
    assert await x.incoming("I just followed you") == 200
    assert not x.sent
    assert len(x.prompts) == int(case in ("model", "stop", "staff"))


@pytest.mark.parametrize("intent", topics.TOPICS)
@pytest.mark.parametrize("locale", ["en", "es"])
def test_new_topic_language_and_link_boundary(intent, locale):
    instruction = dialogue_copy.instruction(intent, locale)
    assert 0 < len(instruction) <= 1200
    groups = json.loads(instruction.split("Phrase groups: ")[1])
    for parts in product(*groups):
        line = " ".join(value for value in parts if value) + ("." if intent == "thanks" else "?")
        rendered = dialogue_copy.render(intent, locale, line, returning=False)
        assert rendered and "https" not in rendered and dialogue_copy.approved(rendered)
        assert not dialogue_copy.approved(rendered + " send ID")
        assert not dialogue_copy.render(intent, locale, line + " want to apply?", returning=True)
        assert not social_guidance.render_public(intent, locale)
