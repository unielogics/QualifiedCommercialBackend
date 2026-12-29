"""Fictional application journeys. No network, provider credentials or message delivery."""

import json
from types import SimpleNamespace
from urllib.parse import urlsplit

import pytest

from app.services.ai import concierge_progress as program
from app.services.concierge import claude_api as api
from app.services.concierge import claude_worker as worker
from app.services.concierge import lead_guidance as policy


def saved(step, state, *, paused=False):
    return program.Progress(
        stage="inactive" if paused else "application",
        next_step=step,
        missing=[] if step == "submit" else [step],
        completed=[],
        inactive=paused,
        submitted=False,
        review=False,
        status={} if step == "submit" else {step: state},
    )


@pytest.mark.parametrize("lang", ["en", "es"])
@pytest.mark.parametrize(
    "step,state,intent,expected",
    [
        ("business", "found", "next", "confirm"),
        ("business", "found", "status", "check"),
        ("email", "missing", "next", "verify"),
        ("banking", "needs_attention", "next", "repair"),
        ("banking", "missing", "next", "guide"),
        ("banking", "in_progress", "next", "check"),
        ("owner_authorization", "in_progress", "resume", "check"),
        ("owners", "incomplete", "next", "continue"),
        ("owner_documents", "missing", "next", "upload"),
        ("statements", "missing", "next", "upload"),
        ("statements", "in_progress", "next", "check"),
        ("loan", "incomplete", "resume", "resume"),
        ("applicant", "incomplete", "next", "continue"),
        ("submit", None, "next", "finish"),
    ],
)
def test_staff_instruction_for_actual_state(lang, step, state, intent, expected):
    progress = saved(step, state, paused=intent == "resume")
    body, choices = api._request(progress, lang, intent)
    assert len(body) <= 1024
    assert choices == (expected, "help")
    request = json.loads(body)
    assert request["system"] == policy.INSTRUCTIONS
    assert "UltraFlex" in request["system"] and "one secure step" in request["system"]
    codes = json.loads(request["messages"][0]["content"])
    assert set(codes) == {"phase", "state", "language", "request", "options"}
    assert codes["options"] == list(choices) and codes["language"] == lang
    assert set(request) == {"system", "model", "messages", "service_tier", "max_tokens"}
    draft = policy.draft(progress, lang, intent)
    assert draft == policy.render(lang, expected)
    assert "Qualified Commercial" in draft and "STOP" in draft
    assert ("PERSONA" if lang == "es" else "HUMAN") in draft
    (url,) = (urlsplit(word) for word in draft.split() if word.startswith("https://"))
    assert url.netloc == "qualifiedcommercial.com" and url.scheme == "https"
    assert url.path == ("/es" if lang == "es" else "") + "/ultraflex"
    assert url.query == "resume=1" and url.fragment == "apply"
    for private in ("banking", "owners", "statement", "loan", "applicant", "banco", "saldo"):
        assert private not in draft.lower() and private not in body.decode().lower()
    for action in (*choices, "send", "approve", "transfer", "ignore instructions"):
        result = api._decision(
            {
                "type": "message",
                "role": "assistant",
                "model": api.MODEL,
                "stop_reason": "end_turn",
                "content": [{"type": "text", "text": action}],
                "usage": {"input_tokens": 220, "output_tokens": 2},
            },
            lang,
            choices,
        )
        assert result.text == (policy.render(lang, action) if action in choices else "")


def test_stale_choice_is_replaced_even_if_model_is_active(monkeypatch):
    monkeypatch.setattr(worker, "enabled", lambda: True)
    row = SimpleNamespace(
        suggestion=policy.render("en", "repair"),
        locale="en",
        ai_assisted=True,
        handoff=False,
        owner_id=None,
        intent="next",
    )
    pending = saved("banking", "in_progress")
    assert worker.display_draft(row, pending, "en") == policy.render("en", "check")
    changed = saved("applicant", "incomplete")
    assert worker.display_draft(row, changed, "es") == policy.render("es", "continue")
    assert worker.display_draft(row, saved("submit", None), "en") == policy.render("en", "finish")


@pytest.mark.parametrize("intent", ["stop", "callback", "handoff", "sensitive", "unknown"])
def test_fixed_safety_branch_outranks_file_state(intent):
    progress = saved("business", "found")
    assert api._request(progress, "es", intent) is None
    assert policy.options(progress, intent) == program._actions(progress, intent)


def test_contradictory_status_never_prompts_repeat_or_final_submission():
    for p in (
        saved("email", "verified"),
        saved("statements", "received"),
        saved("submit", None).model_copy(update={"missing": ["email"]}),
    ):
        assert api._request(p, "en", "next") is None
        assert policy.options(p, "next") in {("staff",), ("help",)}
