"""Local relationship cues for Love focus and personal contact safeguards."""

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


# A focus hint such as a blocked account, a work pause or hesitation about
# a meeting is too broad to impose a no-contact answer in another practice.
_PERSONAL_BOUNDARY = _cue(
    r"(?<!не )заблокир\w* (?:меня|нас)|меня заблокир\w*(?! в (?:crm|системе))|"
    r"(?:он|она|бывш\w*|партнер\w*) (?:меня )?заблокир\w*(?! (?:доступ|карт\w*|счет))|"
    r"в (?:блоке|чс|черном списке)|"
    r"не (?:надо|нужно)(?: (?:больше|мне|ему|ей|снова)){0,3} (?:писать|звонить|связываться)|"
    r"не (?:пиши(?:те)?|звони(?:те)?|приходи(?:те)?|беспокой(?:те)?|тревожь(?:те)?|"
    r"связывай\w*|выходи(?:те)? на связь|контактируй\w*)|"
    r"(?<!не )(?:просил\w*|попросил\w*|просит|запретил\w*|просьб\w*|сказал\w*|умолял\w*)"
    r"(?: \w+){0,5} не (?:(?:мне|ему|ей|больше|снова|никогда|со мной|с ним|с ней) ){0,3}"
    r"(?:писать|звонить|связываться|контактировать|беспокоить|приходить|выходить на связь)|"
    r"(?<!не )(?:просит|попросил\w*|просил\w*|просьб\w*|сказал\w*)(?: \w+){0,4} "
    r"(?:(?:прекратить|закончить|остановить) (?:со мной )?(?:общение|переписку|контакт\w*)|"
    r"(?:прекратить|перестать) (?:ему |ей |мне )?(?:писать|звонить))|"
    r"чтобы (?:\w+ ){0,5}не (?:\w+ ){0,2}(?:писал\w*|звонил\w*|связывал\w*|общал\w*)|"
    r"не (?:хочет|хотят|желает|желают)(?: \w+){0,3} (?:общаться|общения|контакт\w*)|"
    r"(?:оставь(?:те)?|оставить)(?: \w+){0,2} в покое|"
    r"(?:прекрати|перестань)(?:те)? (?:мне )?(?:писать|звонить)|"
    r"против (?:общения|контакта)|отказ\w* (?:от )?(?:общения|контакта)"
)
_WORK_OBJECT = re.compile(r"\b(?:пиши(?:те)?|писать|писал\w*) (?:отчет\w*|код|заявлени\w*)\b")


# Love intake also handles threats, coercion and ambiguous pauses conservatively.
_BOUNDARY = _cue(
    rf"{_PERSONAL_BOUNDARY.pattern}|"
    r"(?<!не )заблокир\w*|блокировк\w*|черн\w* спис\w*|"
    r"не (?:надо|нужно)(?: \w+){0,3} (?:писать|звонить|связываться)|"
    r"не (?:беспокой\w*|тревожь\w*|ищи(?:те)?)|"
    r"(?<!не )(?:просил\w*|попросил\w*|просит|прошу|запретил\w*|просьб\w*|сказал\w*|умолял\w*)"
    r"(?: \w+){0,5} не (?:\w+ ){0,3}"
    r"(?:писать|звонить|связываться|контактировать|беспокоить|приходить)|"
    r"не (?:хоч\w*|готов\w*|жела\w*)(?: \w+){0,3} (?:общаться|встречаться|общения|контакт\w*)|"
    r"(?:просит|попросил\w*) (?:взять )?пауз\w*|заставить (?:его |ее )?ответить"
)
_PROTECTION = _cue(
    r"я (?:сама? )?(?:его |ее |уже )?(?:попросил\w*|просил\w*|прошу|сказал\w*)"
    r"(?: \w+){0,4} (?:(?:прекратить|перестать) (?:мне )?(?:общение|писать|звонить)|"
    r"не выходить на связь)|"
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


def has_personal_contact_boundary(question: str, context: str | None = None) -> bool:
    return any(
        _PERSONAL_BOUNDARY.search(_WORK_OBJECT.sub("", _normalized(text)))
        for text in (question, context)
        if text
    )


_NO_CONTACT_ADVICE = _cue(
    r"не (?:пиши(?:те)?|звони(?:те)?|связывай\w*|выходи(?:те)?(?: \w+){0,2} на связь|"
    r"возобновляй(?:те)? (?:контакт|общение)|"
    r"(?:отправляй|посылай)(?:те)? (?:ему|ей|это|его|ее|письмо|сообщение|черновик))|"
    r"(?:оставь|оставьте) (?:это )?(?:письмо|сообщение|черновик) (?:у )?себ[ея]|"
    r"письмо останется в черновиках|"
    r"(?:писать|звонить|отправлять|связываться)(?: \w+){0,3} не (?:нужно|стоит|надо)|"
    r"не (?:нужно|стоит|надо)(?: \w+){0,3} (?:писать|звонить|отправлять|связываться)"
)


def advises_no_contact(text: str) -> bool:
    """A clear action that can stand on its own in the short preview."""
    return bool(_NO_CONTACT_ADVICE.search(_WORK_OBJECT.sub("", _normalized(text))))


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
