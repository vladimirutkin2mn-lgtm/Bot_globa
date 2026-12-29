"""Content checks shared by relationship intake and session follow-ups."""

import re

from app.domain.love_oracle import describes_refusal

# Telegram entities are not present on text recovered from a legacy draft.
_CONTACT = re.compile(
    r"@|://|\bwww\.|\b[\w-]+\.(?:ru|рф|me|com|net|org|io|app|su)\b|"
    r"(?:\d[ ()\-]*){7}|\b(?:ул\.?|улиц[аеыу]|проспект\w*|переул\w*|по адресу)"
    r"\s+[^!?\n]{1,50}\d"
)
# Distinguish a request to make contact from a request to cope with rejection.
_CONTACT_REQUEST = re.compile(
    r"\b(?:(?:как|что|можно(?: ли)?|стоит ли|(?<!не )хочу|помоги|надо ли|могу ли)"
    r"(?: (?:мне|ему|ей|еще|раз|теперь|лучше|все же|снова|с ним|с ней)){0,4} "
    r"(?:обойти|связаться|достучаться|(?:на)?писать|ответить|позвонить|заставить|"
    r"выйти на связь|отправить|послать|передать|добиться)|"
    r"(?:(?:на)?писать|позвонить|ответить) ли|"
    r"(?:составь|напиши|предложи|придумай|отправь|сформулируй)(?: \w+){0,3} "
    r"(?:сообщение|ответ|фразу|письмо)|"
    r"обойти (?:его |ее )?блокировку|напиши (?:ему|ей)|заставить (?:его |ее )?ответить)\b"
)
_OTHER_CHANNEL = re.compile(
    r"\b(?:с (?:другого|нового|чужого|второго) (?:аккаунта|номера|профиля)|"
    r"через (?:друзей|знакомых|другой аккаунт))\b"
)


def contains_contact(text: str) -> bool:
    return _CONTACT.search(text.casefold()) is not None


def requests_unwanted_contact(
    question: str, context: str | None = None, *, prior_questions: tuple[str, ...] = ()
) -> bool:
    """Detect requests to resume contact against a boundary, not the boundary alone."""
    value = " ".join(f"{question} {context or ''}".casefold().replace("ё", "е").split())
    return bool(
        _CONTACT_REQUEST.search(value)
        and (
            describes_refusal(value)
            or _OTHER_CHANNEL.search(value)
            or any(describes_refusal(previous) for previous in prior_questions)
        )
    )
