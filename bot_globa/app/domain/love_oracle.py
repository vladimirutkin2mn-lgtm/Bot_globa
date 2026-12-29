"""Local focus for an already selected Love Oracle reading. No stored intent."""

import re
from enum import StrEnum


class LoveFocus(StrEnum):
    BOUNDARY = "boundary"
    REPLY = "reply"
    MESSAGE = "message"
    INITIATIVE = "initiative"
    RECIPROCITY = "reciprocity"
    OUTLOOK = "outlook"
    CHANGE = "change"


def _normalized(text: str) -> str:
    return " ".join(re.findall(r"\w+", text.casefold().replace("ё", "е")))


def _cue(pattern: str) -> re.Pattern[str]:
    return re.compile(rf"\b(?:{pattern})\b")


# A safety hint, not a claim about what happened. Silence alone is not a refusal.
_BOUNDARY = _cue(
    r"(?<!не )заблокир\w*|блокировк\w*|в (?:блоке|чс)|черн\w* спис\w*|"
    r"не (?:надо|нужно)(?: \w+){0,3} (?:писать|звонить|связываться)|"
    r"не (?:пиши(?:те)?|звони(?:те)?|приходи(?:те)?|беспокой\w*|тревожь\w*|ищи(?:те)?|"
    r"связывай\w*|выходи(?:те)? на связь|контактируй\w*)|"
    r"(?:просил\w*|попросил\w*|просит|прошу|запретил\w*|просьб\w*|сказал\w*|умолял\w*)"
    r"(?: \w+){0,5} не (?:\w+ ){0,3}"
    r"(?:писать|звонить|связываться|контактировать|беспокоить|приходить)|"
    r"чтобы (?:\w+ ){0,5}не (?:\w+ ){0,2}(?:писал\w*|звонил\w*|связывал\w*)|"
    r"не (?:хоч\w*|готов\w*|жела\w*)(?: \w+){0,3} (?:общаться|встречаться|общения|контакт\w*)|"
    r"(?:оставь|оставить)\w*(?: \w+){0,2} в покое|прекрати\w* (?:мне )?(?:писать|звонить)|"
    r"против (?:общения|контакта)|отказ\w* (?:от )?(?:общения|контакта)|"
    r"(?:просит|попросил\w*) (?:взять )?пауз\w*|заставить (?:его |ее )?ответить"
)
_PROTECTION = _cue(
    r"я (?:его |ее |уже )?(?:попросил\w*|просил\w*|прошу|сказал\w*|заблокировал\w*)"
    r"(?: \w+){0,5} (?:не писать|не звонить|не пиши|оставить меня в покое)|"
    r"я (?:сама? )?(?:его |ее )?заблокировал\w*|"
    r"я не хочу (?:с ним |с ней )?(?:общаться|встречаться|общения|контакта)|"
    r"угрож\w*|угроз\w*|шантаж\w*|преследу\w*|застав\w*(?! задуматься| (?:его |ее )?ответить)|"
    r"принуд\w*|насили\w*|"
    r"поднима\w* (?:на меня )?руку|ударил\w*|избил\w*|боюсь (?:его|ее)"
)
_REPLY = _cue(
    r"(?:как|что|чем)(?: \w+){0,3} (?:ответить|написать|сказать|сформулировать)|"
    r"(?:состав\w*|напиши\w*|предложи\w*|подскажи\w*|придум\w*|сформулир\w*|"
    r"помоги(?: мне)? с|хочу написать)"
    r"(?: \w+){0,3} (?:ответ\w*|сообщени\w*|фраз\w*)"
    r"|помоги(?: мне)? подобрать слова"
)
_MESSAGE = _cue(
    r"что (?:\w+ ){0,3}(?:значит|означает|имел\w* в виду)|"
    r"(?:понять|разбер\w*|разъясни\w*|расшифруй\w*)(?: \w+){0,3} "
    r"(?:сообщени\w*|слов\w*|ответ\w*|фраз\w*|переписк\w*)"
)
_INITIATIVE = _cue(
    r"(?:на)?писать|ответить|позвонить|связаться|проявиться|первый шаг|выйти на связь"
)
_CHANGE = _cue(
    r"что (?:между нами )?(?:изменил|поменял)\w*|что (?:это|теперь) меняет|"
    r"сравни\w*|после (?:нашего )?разбора|"
    r"(?:раньше|прежде|тогда) .{1,180} (?:теперь|сейчас)"
)
_OUTLOOK = _cue(r"куда (?:все |это )?(?:идет|движ\w*)|будущее|перспектив\w*|будем ли мы вместе")
_INVITATION = _cue(
    r"(?:предложил\w*|предлагал\w*|пригласил\w*|позвал\w*|назначил\w*) "
    r"(?:(?:мне|меня|ему|ей|его|ее|на) ){0,2}(?:встретиться|увидеться|встречу)|"
    r"(?:позвал\w*|пригласил\w*|предложил\w*)(?: \w+){0,4} (?:в кино|на свидание|погулять)"
)
_INTEREST = _cue(r"(?:знак|признак) (?:интереса|симпатии)|есть ли взаимность")


def asks_about_invitation(question: str) -> bool:
    """A question about an invitation, not just a mention of a meeting."""
    value = _normalized(question)
    return bool(
        _INVITATION.search(value)
        and (_REPLY.search(value) or _CHANGE.search(value) or _INTEREST.search(value))
    )


def has_contact_boundary(question: str, context: str | None = None) -> bool:
    """Apply contact safeguards to either current input, without inferring memory."""
    return any(
        pattern.search(_normalized(text))
        for text in (question, context)
        if text
        for pattern in (_BOUNDARY, _PROTECTION)
    )


def describes_refusal(text: str) -> bool:
    """Never treat someone seeking protection as the party pursuing contact."""
    value = _normalized(text)
    return bool(_BOUNDARY.search(value) and not _PROTECTION.search(value))


def love_focus(question: str, context: str | None, topic: str) -> LoveFocus:
    """Choose only one emphasis. Explicit requests take precedence over the topic."""
    if has_contact_boundary(question, context):
        return LoveFocus.BOUNDARY
    value = _normalized(question)
    if _REPLY.search(value):
        return LoveFocus.REPLY
    if _INITIATIVE.search(value):
        return LoveFocus.INITIATIVE
    if _CHANGE.search(value):
        return LoveFocus.CHANGE
    if _MESSAGE.search(value) or ("как понять" in value and re.search('[«“"]', question)):
        return LoveFocus.MESSAGE
    if _OUTLOOK.search(value) or topic == "choice":
        return LoveFocus.OUTLOOK
    return LoveFocus.RECIPROCITY
