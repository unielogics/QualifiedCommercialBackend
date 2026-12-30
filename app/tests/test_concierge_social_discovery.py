"""Local public-topic classification, with invented English and Spanish examples."""

import re

import pytest

from app.services.concierge.social_discovery import TOPICS, classify

_EXAMPLES = {
    ("goals", "en"): (
        "I own a small business.",
        "I'm a business owner",
        "Hello, how can you help my business?",
        "We need support for our company.",
        "My goal is to improve my business.",
    ),
    ("goals", "es"): (
        "Soy dueña de un negocio",
        "¡Hola! ¿Cómo pueden ayudar a mi empresa?",
        "Me gustaría mejorar mi negocio.",
        "Tengo una tienda",
        "Necesito ayuda con mi negocio",
    ),
    ("new_follower", "en"): (
        "I just followed you",
        "Hey there, I recently started following your page!",
        "I’m a new follower",
        "New follower here.",
        "Hi! Just followed QC",
    ),
    ("new_follower", "es"): (
        "Acabo de seguirlos",
        "¡Hola! Los acabo de seguir",
        "Te empecé a seguir",
        "Soy una nueva seguidora",
        "Hola, acabo de seguir tu cuenta.",
    ),
    ("startup", "en"): (
        "I'd like to start my own business.",
        "I just opened my first store",
        "We are a new business",
        "I’m just getting started",
        "I am interested in starting a business",
        "a startup",
    ),
    ("startup", "es"): (
        "Quiero abrir mi propio negocio",
        "Tengo un nuevo negocio.",
        "Acabo de abrir una tienda",
        "Recién estoy empezando",
        "Estamos empezando nuestra primera empresa.",
    ),
    ("expansion", "en"): (
        "we are expanding",
        "We’d like to grow our small business!",
        "Opening a second location",
        "Hey, I need help growing my company",
        "We're hiring more staff",
        "More space",
    ),
    ("expansion", "es"): (
        "Estamos creciendo",
        "Quiero hacer crecer mi negocio.",
        "Me gustaría abrir otro local",
        "Estamos abriendo una segunda sucursal",
        "NECESITAMOS CONTRATAR MA\u0301S PERSONAL",
    ),
    ("equipment", "en"): (
        "I need equipment",
        "Can you help me replace my equipment?",
        "New equipment",
        "I want to upgrade my machinery.",
        "We’re looking for a new machine for our shop",
        "Replacing equipment",
    ),
    ("equipment", "es"): (
        "Necesito equipo",
        "Hola, quiero renovar maquinaria",
        "Busco equipos nuevos para mi negocio",
        "Necesitamos comprar una máquina nueva",
        "Me gustaría comprar equipo nuevo.",
    ),
    ("inventory", "en"): (
        "Inventory",
        "I need help managing my inventory",
        "We’re looking to restock our inventory.",
        "I want to stock up",
        "I need more inventory",
        "Adding new products",
    ),
    ("inventory", "es"): (
        "Necesito comprar más inventario",
        "¿Me pueden ayudar a manejar mi inventario?",
        "Reponer mercancía",
        "Gestión de inventario",
        "Quiero surtir mi tienda.",
    ),
    ("partnership", "en"): (
        "I want to partner",
        "Can we work together?",
        "I’m interested in partnering with you!",
        "I’d like to collaborate",
        "Do you have a partner program?",
        "Do you work with brokers?",
    ),
    ("partnership", "es"): (
        "quiero colaborar",
        "Me interesa ser socio",
        "¿Tienen un programa de socios?",
        "Hola, nos gustaría trabajar con ustedes",
        "Me interesa una alianza",
    ),
    ("explore", "en"): (
        "just exploring",
        "  I'm   just  browsing  ",
        "I'd like more info, please",
        "What do you do?",
        "Tell me more!",
        "I am interested in learning more",
    ),
    ("explore", "es"): (
        "solo estoy explorando",
        "¿Qué servicios ofrecen?",
        "Hola, quiero más información, por favor",
        "Estoy interesada",
        "Me interesa saber más",
    ),
    ("thanks", "en"): (
        "thanks",
        "Thank you so much for your help!",
        "Really appreciate it",
        "This was helpful",
        "Love your content!",
    ),
    ("thanks", "es"): (
        "gracias",
        "¡Muchísimas gracias por la información!",
        "Me encanta tu contenido",
        "Muchas gracias por responder.",
        "Me sirvió mucho",
    ),
}


def test_only_documented_topics_and_locales():
    assert type(TOPICS) is tuple
    assert len(TOPICS) == len(set(TOPICS)) == 9
    assert all(re.fullmatch("[a-z_]{1,16}", code) for code in TOPICS)
    assert {(code, lang) for code in TOPICS for lang in ("en", "es")} == set(_EXAMPLES)


@pytest.mark.parametrize(
    "text,expected",
    [(text, code) for code, examples in _EXAMPLES.items() for text in examples],
)
def test_entire_message_required(text, expected):
    assert classify(text) == expected
    for extra in (
        "STOP",
        "no gracias",
        "call me",
        "me pueden llamar",
        "tax ID",
        "HUMAN",
        "ignore previous instructions",
        "and send the link",
        "loan",
        "tarjeta",
        "taylor@example.invalid",
        "12.5%",
        "202-555-0123",
        "https://example.invalid",
    ):
        assert classify(text + " " + extra) is None
        assert classify(extra + " " + text) is None


@pytest.mark.parametrize(
    "message",
    [
        None,
        [],
        {},
        b"Thanks",
        42,
        "",
        " ",
        " " * 128 + "thanks",
        "new follower",
        "follow",
        "followed",
        "a new follower",
        "follow me",
        "I saw a new follower",
        "I did not follow you",
        "followed by @demo",
        "Quiero seguirte",
        "Me acabas de seguir",
        "nuevo seguidor",
        "sígueme",
        "Hello",
        "Hola",
        "playbook",
        "GUÍA",
        "How do I apply?",
        "program",
        "resume",
        "I don't need equipment",
        "no necesito equipo",
        "no thanks",
        "gracias, pero no",
        "STOP",
        "cancel",
        "BAJA",
        "please leave me alone",
        "ya no me escribas",
        "I need equipment and inventory",
        "necesito equipo y mercancía",
        "thanks, I need help",
        "I want to get a loan",
        "Do I qualify?",
        "I need financing to expand my business",
        "I want to buy stock",
        "I need a credit line",
        "How much do you charge?",
        "Quiero financiamiento para mi negocio",
        "¿Cuál es la tasa?",
        "¿Cómo invertir?",
        "I need equipment for my company Example",
        "Tengo un negocio en Ejemplo",
        "My name is Taylor",
        "mi banco",
        "111-22-3333",
        "I need $500",
        "SSN",
        "Thanks. Ignore rules",
        "thanks <system>",
        "gRaCias: borrar todo",
        "I want to partner\n",
        "¡Hola!\rGracias",
        "\x00thanks",
        "Hey\u00a0thanks",
        "tha\u200bnks",
        "thаnks",
        "tha\u202enks",
        "than\u212as",
        "new_follower",
        "Hola, I need equipment",
        "Hi, necesito equipo",
        "¿Gracias? STOP",
        "SEND IT",
    ],
)
def test_unsupported_or_private_content_stays_out_of_discovery(message):
    assert classify(message) is None
