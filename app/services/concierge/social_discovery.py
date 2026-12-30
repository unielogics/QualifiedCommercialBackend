"""Local public topics for a person-initiated DM. Never infer a follow or consent.

Rules describe the whole utterance, including optional conversational framing.
No slot accepts a name, an amount, a business description or other free text.
Only the two fixed codes leave this module.
"""

import re
import unicodedata

# Reuse verb phrases across goals. A fragment can be a direct answer to a
# question, e.g. "new equipment". Never extract a keyword from a longer DM.
_WANT = (
    r"(?:(?:i|we) (?:want|need|plan|hope|would like) to|(?:i|we)'d like to|"
    r"(?:i'm|i am|we're|we are) (?:looking|planning|hoping) to|looking to|"
    r"(?:my|our) goal is to|how (?:can|do) (?:i|we)|can you help (?:me|us))"
)
_AM = r"(?:i'm|i am|we're|we are)"
_DOING = rf"(?:{_AM} (?:interested in )?|interested in )?"
_NEED = r"(?:(?:i|we) (?:need|want)|(?:i'm|i am|we're|we are) looking for|looking for)"
_BUSINESS = r"(?:my|our|a) (?:small )?(?:business|company|shop|store)"
_EQUIPMENT = r"(?:(?:new|more|better|some|my|our) )?(?:equipment|machinery|a new machine)"
_STOCK = r"(?:(?:my|our|more|new|the) )?inventory"

_EN = {
    "goals": (
        rf"(?:i|we) (?:run|own|manage|have) {_BUSINESS}|"
        r"(?:i'm|i am) a (?:small )?business owner|"
        rf"(?:{_NEED} (?:help|support) (?:with|for)|how can you help) {_BUSINESS}|"
        rf"{_WANT} (?:strengthen|improve|manage|streamline) {_BUSINESS}|"
        r"(?:can|how can) you help (?:small )?business owners|business support"
    ),
    "new_follower": (
        r"(?:(?:i|we) )?(?:just|recently) (?:followed|started following) "
        r"(?:you|your page|your account|qc|qualified commercial)|"
        r"(?:i'm|i am) a new follower|new follower here|(?:i|we) just followed"
    ),
    "startup": (
        rf"(?:{_AM} )?(?:a )?(?:new business|startup|start-up)|"
        r"(?:my|our) business is new|(?:i'm|i am) a new business owner|"
        r"(?:i|we) (?:have|run|own) (?:a new business|a startup)|"
        rf"(?:{_WANT} (?:start|open|launch)|{_DOING}(?:starting|opening|launching)|"
        r"(?:i|we) (?:just |recently )?(?:started|opened|launched)) "
        r"(?:a|my|our) (?:(?:new|own|first|small) )?(?:business|company|shop|store)|"
        rf"(?:{_AM} )?just getting started(?: with (?:my|our) business)?"
    ),
    "expansion": (
        r"(?:business )?(?:growth|expansion)|(?:my|our) business is growing|"
        rf"(?:{_WANT} (?:expand|grow)|(?:{_DOING}|{_NEED} help )(?:expanding|growing))"
        rf"(?: {_BUSINESS})?|(?:{_WANT} open|{_DOING}opening) "
        r"(?:another|a second|a new) (?:location|branch)|"
        rf"(?:{_NEED} |adding )?more space|"
        rf"(?:{_WANT} hire|{_DOING}hiring) (?:more )?(?:people|staff|employees)"
    ),
    "equipment": (
        rf"(?:(?:{_NEED}(?: help with)?|{_WANT} (?:buy|get|upgrade|replace|purchase)|"
        rf"{_DOING}(?:buying|upgrading|replacing)) )?{_EQUIPMENT}(?: for {_BUSINESS})?"
    ),
    "inventory": (
        rf"(?:{_NEED} )?{_STOCK}|inventory management|"
        rf"(?:{_WANT} (?:manage|restock|buy|increase|replenish)|"
        rf"(?:{_DOING}|{_NEED} help (?:with )?)(?:managing|buying|restocking)) {_STOCK}|"
        rf"{_NEED} help with {_STOCK}|{_WANT} (?:restock|stock up)|"
        r"restocking|adding new products"
    ),
    "partnership": (
        rf"{_WANT} (?:partner|collaborate|work together|become a partner)(?: with you)?|"
        r"(?:can we|could we) (?:partner|collaborate|work together)|"
        rf"(?:{_AM} )?interested in (?:a partnership|partnering(?: with you)?|collaborating)|"
        r"do you (?:have a partner program|work with brokers)|partnerships?|partner program"
    ),
    "explore": (
        rf"(?:{_AM} )?(?:just )?(?:exploring|browsing|curious|interested|looking around)|"
        rf"(?:{_AM} )?(?:just )?exploring (?:my|our) options|"
        rf"(?:{_NEED} |i'd like |can i get )?(?:more )?(?:info|information)|"
        rf"{_WANT} (?:learn|know) more|{_DOING}learning more|(?:can you )?tell me more|"
        r"what do you do|what (?:services )?do you offer|how does (?:this|it) work|"
        r"how can you help(?: me| us)?|i saw your (?:post|video) and i'm interested"
    ),
    "thanks": (
        r"(?:thanks|thank you)(?: so much| a lot| very much)?"
        r"(?: for (?:your help|the help|the info|the information|sharing|the reply))?|"
        r"(?:i )?(?:really )?appreciate (?:it|your help)|(?:this|that) was helpful|"
        r"(?:great|helpful) (?:content|post|video)|(?:i )?love your (?:content|posts|videos)"
    ),
}

_QUIERO = (
    r"(?:quiero|queremos|necesito|necesitamos|quisiera|busco|me gustaria|nos gustaria|"
    r"estoy buscando|estamos buscando|mi meta es|mi objetivo es|como puedo|como podemos|"
    r"me (?:puedes|pueden) ayudar a)"
)
_NEGOCIO = r"(?:mi|nuestro|un) (?:negocio|local|comercio)|(?:mi|nuestra|una) (?:empresa|tienda)"
_EQUIPO = r"(?:equipo(?: nuevo)?|equipos(?: nuevos)?|maquinaria(?: nueva)?|una maquina(?: nueva)?)"
_INVENTARIO = r"(?:(?:mi|nuestro|el|mas) )?inventario|(?:(?:mi|nuestra|la|mas) )?mercancia"

_ES = {
    "goals": (
        rf"(?:tengo|tenemos|manejo|administro|dirijo) (?:{_NEGOCIO})|"
        r"soy (?:dueño|dueña|propietario|propietaria) de un negocio|"
        rf"(?:{_QUIERO} (?:ayuda|apoyo) (?:con|para)|como (?:pueden|puedes) ayudar a|"
        rf"{_QUIERO} (?:mejorar|administrar|fortalecer)) (?:{_NEGOCIO})"
    ),
    "new_follower": (
        r"(?:acabo|acabamos) de seguir(?:te|los|les|las| su pagina| tu cuenta| a qc)|"
        r"(?:te|los|les|las) (?:acabo de seguir|empece a seguir)|"
        r"(?:soy (?:un |una )?nuev[oa] seguidora?|nuev[oa] seguidora? por aqui)"
    ),
    "startup": (
        r"(?:un )?(?:negocio nuevo|nuevo negocio)|(?:una )?nueva empresa|"
        r"(?:tengo|tenemos) (?:un negocio nuevo|un nuevo negocio|una nueva empresa)|"
        rf"(?:{_QUIERO} (?:abrir|empezar|iniciar|montar|crear)|"
        r"(?:estoy |estamos )?(?:abriendo|iniciando|empezando)|"
        r"(?:acabo|acabamos) de (?:abrir|empezar|iniciar|crear)) "
        r"(?:(?:un|mi|nuestro) (?:(?:nuevo|primer|propio) )?negocio|"
        r"(?:una|mi|nuestra) (?:(?:nueva|primera|propia) )?(?:empresa|tienda))|"
        r"(?:apenas |recien )?(?:estoy|estamos) empezando"
    ),
    "expansion": (
        r"(?:crecimiento|expansion)(?: de mi negocio)?|mi negocio esta creciendo|"
        rf"{_QUIERO} (?:hacer crecer|ampliar|expandir) (?:{_NEGOCIO})|"
        rf"{_QUIERO} (?:crecer|expandirme|expandirnos)|"
        r"(?:estoy|estamos) (?:creciendo|expandiendo (?:mi|nuestro) negocio)|"
        rf"(?:{_QUIERO} abrir|estamos abriendo) (?:otro local|otra tienda|una segunda sucursal)|"
        rf"{_QUIERO} contratar (?:mas )?(?:personal|empleados)|(?:{_QUIERO} )?mas espacio"
    ),
    "equipment": (
        rf"(?:{_QUIERO} (?:(?:comprar|renovar|reemplazar|conseguir) )?)?"
        rf"{_EQUIPO}(?: para (?:{_NEGOCIO}))?"
    ),
    "inventory": (
        rf"(?:{_QUIERO} )?(?:{_INVENTARIO})|(?:manejo|gestion) de inventario|"
        rf"(?:{_QUIERO} (?:ayuda para )?(?:manejar|administrar|comprar|reponer|aumentar|"
        rf"organizar|renovar)|{_QUIERO} ayuda con) (?:{_INVENTARIO})|"
        r"reponer mercancia|agregar productos|"
        rf"{_QUIERO} (?:surtir|abastecer) (?:{_NEGOCIO})"
    ),
    "partnership": (
        rf"{_QUIERO} (?:colaborar|asociarme|trabajar)(?: con ustedes| contigo)|"
        rf"{_QUIERO} (?:colaborar|ser soci[oa]|hacer una alianza)|"
        r"me interesa (?:colaborar|una alianza|ser soci[oa])|podemos trabajar juntos|"
        r"tienen (?:un )?programa de socios|colaboracion|alianza comercial"
    ),
    "explore": (
        r"(?:(?:solo )?(?:estoy|estamos) |solo )(?:explorando|mirando|viendo opciones)|"
        r"(?:estoy interesad[oa]|me interesa|tengo curiosidad)|"
        rf"(?:{_QUIERO} |me (?:puedes|pueden) (?:dar|mandar|enviar) )?(?:mas )?informacion|"
        rf"(?:{_QUIERO}|me interesa) (?:saber|conocer) mas|cuentame mas|"
        r"que hacen|que servicios ofrecen|como funciona(?: esto)?|como me (?:pueden|puedes) ayudar"
    ),
    "thanks": (
        r"(?:(?:muchas|mil|muchisimas) )?gracias(?: por (?:tu ayuda|su ayuda|la ayuda|"
        r"la informacion|compartir|responder|la respuesta))?|"
        r"(?:te|se lo) agradezco(?: mucho)?|me (?:gusta|encanta) (?:su|tu) contenido|"
        r"(?:muy )?buen(?: contenido| video)|me sirvio mucho"
    ),
}

TOPICS = tuple(_EN)
_RULES = {
    locale: tuple((topic, re.compile(rule)) for topic, rule in grammar.items())
    for locale, grammar in (("en", _EN), ("es", _ES))
}
_ENVELOPE = {
    "en": re.compile(
        r"(?:(?:(?:hi|hello|hey)(?: there)?|good morning|good afternoon|good evening)"
        r"[,!.]? )?(.+?)(?:,? please)?[!?.]?"
    ),
    "es": re.compile(
        r"(?:¡?(?:hola|buenas|buenos dias|buenas tardes|buenas noches)[,!.]? )?"
        r"[¿¡]?(.+?)(?:,? por favor)?[!?.]?"
    ),
}
_CHARS = re.compile("[a-zA-ZÁÉÍÓÚÑÜáéíóúñü\u0301\u0303\u0308 '’.,?!¿¡-]+")
_ACCENTS = str.maketrans("áéíóú", "aeiou")


def classify(text: str) -> tuple[str, str] | None:
    """Match a single unambiguous public utterance. Do not log or retain it."""
    if type(text) is not str or not 1 <= len(text) <= 128 or not _CHARS.fullmatch(text):
        return None
    phrase = " ".join(unicodedata.normalize("NFC", text).lower().replace("’", "'").split())
    result = None
    for locale, rules in _RULES.items():
        value = phrase.translate(_ACCENTS) if locale == "es" else phrase
        if not (match := _ENVELOPE[locale].fullmatch(value)):
            continue
        for topic, pattern in rules:
            if pattern.fullmatch(match[1]):
                if result:
                    return None
                result = topic, locale
    return result
