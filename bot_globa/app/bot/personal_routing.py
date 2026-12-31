"""Offline intent rules for private intake. No user text is cached or logged."""

from __future__ import annotations

import re
from dataclasses import dataclass

from app.bot.horoscope_flow import HOROSCOPE_FLOW
from app.bot.horoscope_question import (
    ASK_SCOPE,
    astrology_scope,
    declined_practices,
    other_practices,
)
from app.bot.persona_flow import ReadingFlow
from app.bot.persona_flows import LOVE_ORACLE_FLOW, MYSTICAL_PSYCHOLOGIST_FLOW, TAROT_FLOW
from app.domain.love_oracle import asks_about_invitation, has_contact_boundary


@dataclass(frozen=True, slots=True)
class RouteChoice:
    flow: ReadingFlow
    topic: str
    clarify: bool = False


def _words(pattern: str) -> re.Pattern[str]:
    """Match word families at token boundaries, including hyphenated compounds."""
    return re.compile(rf"\b(?:{pattern})\b")


# Finite Russian inflection families. Alternate stems such as тревог-/тревож-,
# писать/пишет and выбор/выбирать cannot all be matched by literal substrings.
_WORK = _words(
    r"работ\w*|сотрудни\w*|начальни\w*|руководител\w*|коллег\w*|карьер\w*|деньг\w*|денег|"
    r"финанс\w*|бизнес\w*|проект\w*|увол\w*|оф{1,2}ер\w*|должност\w*|повышени\w*|"
    r"зарплат\w*|преми[ияюей]|собеседовани\w*|собес(?:а|у|е|ом|ы|ах|ов)?|"
    r"найм\w*|заказчик\w*|клиент\w*|свое дело|(?:рабоч|делов)\w* встреч\w*|"
    r"тимлид\w*|ваканси\w*|распределени\w* задач|по смене|трудоустройств\w*"
)
_DECISION = _words(
    r"выб(?:ор\w*|ир\w*|ра\w*)|вариант\w*|решени\w*|решиться ли|стоит ли|"
    r"что лучше|что предпочесть|соглашаться ли|либо|или"
)
# Compare two actions by the user, not two guesses about a partner's behaviour.
_MY_OPTION = r"если (?:я )?(?:не )?(?:соглашусь|откажусь|приму|отклоню|пойду|встречусь|поеду)"
_TWO_OUTCOMES = re.compile(
    rf"\bчто (?:будет|изменится|произойдет),? {_MY_OPTION}\b"
    r"(?: \w+){0,5}[,.?]? (?:(?:а|и|или) )?(?:что (?:будет )?(?:[—–-] )?)?"
    rf"{_MY_OPTION}\b(?: \w+){{0,5}}[.!?…]*$"
)
_REPEAT = _words(
    r"(?<!не )повторя\w*|снова|опять|каждый раз|раз за разом|в (?:второй|третий|очередной) раз|"
    r"вечно|в каждо[йм] (?:паре|союзе)|в каждых отношениях|по сто раз|"
    r"как только|все время|одно и то же|одн\w* и ту же|по (?:одному )?сценарию|по кругу|паттерн\w*"
)
_REFLECTION = _words(
    r"почему (?:же )?(?:я|у меня|меня)|разобраться в себе|мне трудно|"
    r"самосабот\w*|саботир\w*|себе меша\w*|меша\w* (?:сам\w* )?себе|"
    r"чувство вины|виню себя|злюсь на себя|мне неловко|не уверен\w* в себе|"
    r"обесценива\w*|сомнева\w* в себе|не могу перестать|как перестать|"
    r"боюсь|страшит|боязн\w*|страх(?:а|и|ом|ов|у|е|ами)?|страшно|трево(?:г|ж)\w*|"
    r"волну\w*|переживаю|выгора\w*|выгорел\w*|тянет к|недоступн\w*|"
    r"внутренн\w* конфликт\w*|повторя\w*|паттерн\w*"
)
_BEHAVIOUR = _words(
    r"броса(?:ю|ть)|откладыва(?:ю|ть)|молчу|отступа(?:ю|ть)|попадаю|выбираю|влюбляюсь|"
    r"загораюсь|сбегаю|избегаю|закрываюсь|отказываюсь|нахожу (?:повод|причину|предлог) "
    r"(?:отказаться|сбежать|отступить)|по одному сценарию|одно и то же|не получается"
)
_WORK_SETTING = _words(r"планерк\w*|рабоч\w* (?:созвон\w*|совещани\w*)")
_INNER_CONFLICT = _words(
    r"внутренн\w* (?:конфликт|противоречи)\w*|(?:часть меня|часть во мне)\b"
    r"[^.!?]{1,100}\bдругая|меня разрывает между|"
    r"(?:откуда|почему) (?:у меня|во мне) (?:(?:эти|такие) )?(?:эмоциональные )?качели|"
    r"почему я то хочу\b[^.!?]{1,64}\bто (?:нет|не хочу)"
)
_WISH_AND_FEAR = _words(r"хочу\b[^.!?]{1,80}\bно (?:я )?(?:боюсь|мне страшно)")
_RETREAT = _words(
    r"(?:берусь|начинаю|загораюсь)\b[^.!?]{1,80}\b(?:отступаю|сдаюсь|бросаю|отказываюсь)"
)
_OTHER_INQUIRY = _words(
    r"(?:он|она|ему|ей|партнер\w*|муж|жена) (?:\w+ ){0,2}"
    r"(?:(?:понять|разобрать) (?:лучше )?себя|разобраться в себе)"
)
_BLAME = r"(?:грызть|винить|обвинять|корить|ругать)"
_SELF_BLAME = r"(?:грызу|виню|обвиняю|корю|ругаю)"
_SELF_INQUIRY = _words(
    r"(?:понять|разобрать) (?:лучше )?себя|разобраться в себе|"
    r"внутренн\w* рол\w*|(?:мою|свою) реакцию|"
    r"(?:почему|отчего) я (?:\w+ ){0,3}(?:реагирую|закрываюсь|молчу|злюсь|обижаюсь|боюсь|замираю)|"
    r"почему мне (?:так )?(?:трудно|сложно|страшно)|(?:почему|зачем) меня тянет \w+ть|"
    rf"как (?:мне )?перестать (?:себя {_BLAME}|{_BLAME} себя)|"
    rf"себя {_SELF_BLAME}|{_SELF_BLAME} себя|"
    r"как (?:мне )?(?:взять себя в руки|успокоиться|собраться с мыслями)|"
    r"как (?:мне )?справиться с (?:тревогой|волнением|переживаниями|паникой|страхом)|"
    r"(?:перестать|начинаю|продолжаю) (?:себя накручивать|накручивать себя)|накручиваю себя|"
    r"(?:прокручиваю|перебираю|разбираю) (?:\w+ ){0,3}в голове|"
    r"прокручиваю (?:\w+ ){0,2}(?:разговор|сказанное|слова)"
)
_RELATIONSHIP = _words(r"отношени\w*")
_NON_ROMANTIC = _words(
    r"мам\w*|пап\w*|отец|отц\w*|родител\w*|сын\w*|доч\w*|брат\w*|сестр\w*|"
    r"семейн\w* встреч\w*|родственни\w*|бабушк\w*|дедушк\w*|"
    r"учител\w*|преподавател\w*|тренер\w*|врач\w*"
)
_CHANGED = _words(r"отношени\w*.{0,40}\bизмен(?:ил|ила|ились|илось|яется|яются)")
_COUPLE = _words(
    r"любов\w*|влюб\w*|роман с|бывш\w*(?!\w| (?:началь|коллег|руковод|работод))|"
    r"муж(?:а|ем|у)?|жен(?:а|у|ы|ой|е)|жених\w*|невест\w*|парень|парн[яюе]|парнем|"
    r"девушк\w*|встречаемся|ссор\w* в паре|между нами|в паре|свидани\w*|"
    r"расста\w*|разрыв\w*|развод\w*|"
    r"пауз\w* в отношени\w*|после ссоры|ревн\w*|измен(?:а|ы|е|у|ой)|изменил\w* (?:мне|ему|ей)|"
    r"люблю (?:его|ее|коллег\w*)|отношение ко мне|(?:он|она|бывш\w*) вернет\w*"
)
_AFFECTION = _words(r"чувств\w*|любит\w*|нрав\w*|скуча\w*|симпати\w*|взаимн\w*")
_CONTACT = _words(
    r"(?:на)?писа\w*|(?:на)?пиш\w*|ответи\w*|отвеча\w*|отвечу|"
    r"(?:по)?звон\w*|проявит\w*|связаться|первый шаг|переписк\w*|обща\w*|"
    r"помири\w*|примирени\w*|ссориться|разговар\w*|переводит тему|"
    r"(?:зовет|предлагает|приглашает) (?:меня )?(?:встретиться|увидеться)|"
    r"(?:позва|пригласи)\w* (?:\w+ )?на свидани\w*|"
    r"(?:вернуть|сохранить) (?:\w+ ){0,3}(?:близость|нежность)|"
    r"пропада\w*|игнориру\w*|после ссоры"
)
_PARTNER_ACTION = _words(r"(?:его|ее) (?:поступк\w*|поведени\w*|действи\w*)")
_PERSON = _words(r"он|она|ему|ей|него|нее|с ним|с ней|ко мне|пишет мне|мне пишет")
_DIRECTION = _words(
    r"(?:будем|останемся|можем быть)(?: ли)?(?: мы)?(?: еще)? вместе|"
    r"(?:мы|нам)(?: с (?:ним|ней))? по пути|что будет между|куда (?:все|это) (?:идет|движ\w*)|"
    r"съезжа\w*|разойтись|сойдемся|отдаля\w*|куда движ\w*|шанс на что-то серьезное|"
    r"что будет с (?:нашими )?отношениями|отношени\w*.{0,24}"
    r"(?:будущее|шанс|законч\w*)|расста(?:ться|ваться)|будущее у нас|как мы с (?:ней|ним) будем"
)
_END_RELATIONSHIP = _words(
    r"(?:продолжа\w*|сохран\w*|заканчива\w*|закончить|спас\w*|разорва\w*) "
    r"(?:(?:мне|ли|эти|наши) ){0,2}отношения"
)
_NEGATED_TOPIC = _words(r"не (?:про|о|об) (?:отношени\w*|любов\w*|работ\w*|карьер\w*)")


def _normalized(question: str) -> str:
    return " ".join(question.casefold().replace("ё", "е").split())


def has_reflection_context(question: str) -> bool:
    """Personal cues shared with home intake, independent of any practice choice."""
    value = _OTHER_INQUIRY.sub(" ", _normalized(question))
    return bool(
        _SELF_INQUIRY.search(value) or _INNER_CONFLICT.search(value) or _RETREAT.search(value)
    )


def _love_topic(value: str) -> str:
    if _DIRECTION.search(value) or _END_RELATIONSHIP.search(value):
        return "choice"
    if _CONTACT.search(value) or asks_about_invitation(value):
        return "communication"
    if _AFFECTION.search(value):
        return "love"
    if _REPEAT.search(value) and "довер" not in value:
        return "repeating_pattern"
    return "boundaries"


def _reflection_topic(value: str) -> str:
    if (
        _REPEAT.search(value)
        or (_RETREAT.search(value) and not re.search(r"\b(?:впервые|в первый раз)\b", value))
        or (_BEHAVIOUR.search(value) and "перестать" in value)
    ):
        return "repeating_pattern"
    if _INNER_CONFLICT.search(value) or _WISH_AND_FEAR.search(value):
        return "decision"
    if _COUPLE.search(value) or _RELATIONSHIP.search(value):
        return "love"
    if _WORK.search(value) or _WORK_SETTING.search(value):
        return "work"
    return "self_reflection"


def _within(value: str, mode: str) -> RouteChoice | None:
    if mode == "astro":
        scope = astrology_scope(value, chosen=True) or ASK_SCOPE
        return RouteChoice(HOROSCOPE_FLOW, scope, scope == ASK_SCOPE)
    if mode == "love":
        return RouteChoice(LOVE_ORACLE_FLOW, _love_topic(value))
    if mode == "reflection":
        return RouteChoice(MYSTICAL_PSYCHOLOGIST_FLOW, _reflection_topic(value))
    if mode == "work":
        return RouteChoice(TAROT_FLOW, "decision" if _DECISION.search(value) else "work")
    if mode != "tarot":
        return None
    if "карту дня" in value or "карта дня" in value:
        topic = "general_forecast"
    elif _WORK.search(value):
        topic = "work"
    elif _DECISION.search(value) or _TWO_OUTCOMES.search(value):
        topic = "decision"
    elif _REPEAT.search(value):
        topic = "repeating_pattern"
    elif _COUPLE.search(value) or _RELATIONSHIP.search(value):
        topic = "love"
    else:
        topic = "general_forecast"
    return RouteChoice(TAROT_FLOW, topic)


def route_within_practice(question: str, mode: str) -> RouteChoice | None:
    if mode == "psy":
        return _within(_normalized(question), "reflection")
    if mode not in ("love", "astro", "tarot"):
        return None
    return _within(_normalized(question), mode)


def route_from_clarification(question: str, mode: str) -> RouteChoice | None:
    if mode not in ("love", "reflection", "work"):
        return None
    return _within(_normalized(question), mode)


def choose_route(question: str) -> RouteChoice:
    """Decide both the next screen and the topic from the same input, once."""
    value = _NEGATED_TOPIC.sub(" ", _normalized(question))
    choice = _infer_route(value)
    if choice.flow is TAROT_FLOW and "tarot" in declined_practices(value):
        # A work/decision topic alone never authorizes a declined spread.
        return RouteChoice(MYSTICAL_PSYCHOLOGIST_FLOW, _reflection_topic(value), clarify=True)
    return choice


def _infer_route(value: str) -> RouteChoice:
    if scope := astrology_scope(value):
        return RouteChoice(HOROSCOPE_FLOW, scope, scope == ASK_SCOPE)
    requested = other_practices(value)
    if len(requested) == 1 and (selected := _within(value, requested[0])):
        return selected

    work = bool(_WORK.search(value))
    relationship = bool(_RELATIONSHIP.search(value))
    repeat = bool(_REPEAT.search(value))
    # A declined practice is neither an explicit choice nor an automatic fallback.
    allow_reflection = (
        not re.search(r"\bвнутренн\w* разбор\w*\b", value) or "reflection" in requested
    )
    # Let a final concrete request override an earlier description of a reaction.
    focus = re.split(
        r"[.!?…] |\b(?:главный вопрос|главное)[:, —–-]+|, но (?=(?:почему|зачем|как|что) )",
        value,
    )[-1]
    own_reaction = allow_reflection and has_reflection_context(value)
    reflection_text = value
    if (
        own_reaction
        and focus != value
        and not has_reflection_context(focus)
        and any(
            pattern.search(focus)
            for pattern in (
                _DECISION,
                _PERSON,
                _WORK,
                _COUPLE,
                _RELATIONSHIP,
                _DIRECTION,
                _AFFECTION,
            )
        )
    ):
        own_reaction = False
        reflection_text = focus
    reflective = allow_reflection and bool(
        own_reaction
        or _REFLECTION.search(reflection_text)
        or (repeat and _BEHAVIOUR.search(reflection_text))
    )
    # Do not infer romance from the words «Любовный оракул» in a refusal.
    if "love" not in requested and re.search(r"\bлюбовн\w+ оракул\w*\b", value):
        value = re.sub(r"\bлюбовн\w+ оракул\w*\b", " ", value)
        if reflective:
            return RouteChoice(MYSTICAL_PSYCHOLOGIST_FLOW, _reflection_topic(value))
    couple = bool(_COUPLE.search(value))
    # A concrete question can override background context from an earlier sentence.
    if work and couple and "между нами" in value and _AFFECTION.search(value):
        return RouteChoice(LOVE_ORACLE_FLOW, _love_topic(value))
    if work and focus != value:
        if (
            _AFFECTION.search(focus)
            and re.search(r"\b(?:ко мне|нравлюсь|любит ли (?:он |она )?меня)\b", focus)
            and not _WORK.search(focus)
        ):
            if _NON_ROMANTIC.search(value):
                return RouteChoice(TAROT_FLOW, "work", clarify=True)
            return RouteChoice(LOVE_ORACLE_FLOW, _love_topic(focus))
        if (_DIRECTION.search(focus) and (couple or relationship)) or _END_RELATIONSHIP.search(
            focus
        ):
            return RouteChoice(LOVE_ORACLE_FLOW, "choice")
        if couple and _CONTACT.search(focus) and not _WORK.search(focus):
            return RouteChoice(LOVE_ORACLE_FLOW, "communication")
        if _WORK.search(focus) and not _COUPLE.search(focus):
            if allow_reflection and _REFLECTION.search(focus) and "как справиться" in focus:
                return RouteChoice(MYSTICAL_PSYCHOLOGIST_FLOW, "self_reflection")
            if allow_reflection and has_reflection_context(focus):
                return RouteChoice(MYSTICAL_PSYCHOLOGIST_FLOW, _reflection_topic(focus))
            return RouteChoice(TAROT_FLOW, "work")
    if own_reaction:
        return RouteChoice(MYSTICAL_PSYCHOLOGIST_FLOW, _reflection_topic(value))
    if work:
        # Workplace communication alone is not romantic. A personal pattern
        # at work is distinct from a request for a career decision.
        if couple or _CHANGED.search(value):
            return RouteChoice(TAROT_FLOW, "work", clarify=True)
        if repeat and reflective:
            return RouteChoice(MYSTICAL_PSYCHOLOGIST_FLOW, "repeating_pattern")
        return RouteChoice(TAROT_FLOW, "work")

    # An explicitly requested practice was handled above. Don't reintroduce
    # a declined spread or treat a contact boundary as a choice of two paths.
    if (
        _TWO_OUTCOMES.search(value)
        and not re.search(r"\b(?:таро|расклад\w*|карт\w*)\b", value)
        and not has_contact_boundary(value)
    ):
        return RouteChoice(TAROT_FLOW, "decision")
    if reflective and repeat:
        return RouteChoice(MYSTICAL_PSYCHOLOGIST_FLOW, "repeating_pattern")
    if _NON_ROMANTIC.search(value) and not couple:
        if reflective:
            return RouteChoice(MYSTICAL_PSYCHOLOGIST_FLOW, _reflection_topic(value))
        if relationship:
            return RouteChoice(TAROT_FLOW, "general_forecast", clarify=True)
    if relationship and (
        _PARTNER_ACTION.search(value)
        or (
            _PERSON.search(value)
            and re.search(r"\b(?:молчит|замолчал[аи]?|не отвечает)\b", value)
            and re.search(r"\bдля (?:наших|этих) отношений\b", focus)
        )
    ):
        return RouteChoice(LOVE_ORACLE_FLOW, _love_topic(value))
    if (
        couple
        or _DIRECTION.search(value)
        or _END_RELATIONSHIP.search(value)
        or (
            not _NON_ROMANTIC.search(value)
            and _PERSON.search(value)
            and (_CONTACT.search(value) or _AFFECTION.search(value) or asks_about_invitation(value))
        )
    ):
        return RouteChoice(LOVE_ORACLE_FLOW, _love_topic(value))
    if reflective:
        return RouteChoice(MYSTICAL_PSYCHOLOGIST_FLOW, _reflection_topic(value))
    if _DECISION.search(value):
        return RouteChoice(TAROT_FLOW, "decision")
    return RouteChoice(TAROT_FLOW, "general_forecast", clarify=relationship)


def needs_route_clarification(question: str) -> bool:
    return choose_route(question).clarify
