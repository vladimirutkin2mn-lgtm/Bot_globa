"""Local checks for a relationship question before storing or generating it."""

import re

from aiogram.fsm.context import FSMContext
from aiogram.types import Message

from app.bot.home_question import cancels_personal_input, show_home
from app.domain.love_contact import contains_contact, requests_unwanted_contact

PRIVACY_HINT = (
    "Перескажите ситуацию своими словами, без пересылки, имён, контактов и ссылок. "
    "Вопрос можно написать прямо здесь."
)
BOUNDARY_HINT = (
    "Если человек попросил прекратить общение или заблокировал вас, оставьте ему "
    "пространство. Не ищите другой способ связаться. Можно написать здесь, "
    "что сейчас труднее всего пережить."
)
CANCEL_HINT = "Отменено. Напишите здесь другой вопрос или выберите практику."
ACCOUNT_HINT = "Откройте /start → «Ещё» → «Покупки». По вопросам оплаты есть /paysupport."

_CONTACT_ENTITIES = frozenset(
    {"mention", "text_mention", "phone_number", "email", "url", "text_link", "bank_card"}
)
_DECLINE = re.compile(
    r"(?:(?:я )?(?:больше )?не (?:хочу|нуж\w*|надо)(?: (?:любовн\w* |внутренн\w* |эт\w* )?"
    r"(?:разбор\w*|оракул\w*|анализ\w*)(?: отношени\w*)?)?|стоп|отмена|отмени разбор)"
)
_ACCOUNT = re.compile(
    r"\b(?:баланс\w* (?:сеанс\w*|разбор\w*)|"
    r"(?:мой|посмотреть|проверить|где|узнать) баланс(?! (?:между|жизни|работы))|"
    r"сколько (?:у меня |осталось )*сеанс\w*|"
    r"платеж\w*(?! (?:за |по |на |в |ипотечн|кредитн))|оплат\w* (?:разбор\w*|сеанс\w*)|"
    r"сколько стоит (?:внутренний )?разбор|купи\w* (?:ещ[её] )?(?:один )?"
    r"(?:внутренний )?разбор\w*|пополн\w* баланс|"
    r"подписк\w* (?:numa|нума)|отключить подписку|возврат денег)\b"
)


def love_input_hint(
    question: str, message: Message | None = None, *, context: str | None = None
) -> str | None:
    """Return safe, fixed copy only. The crisis middleware runs before handlers."""
    if message is not None and (
        getattr(message, "forward_origin", None)
        or any(
            entity.type in _CONTACT_ENTITIES for entity in getattr(message, "entities", None) or ()
        )
    ):
        return PRIVACY_HINT
    current = " ".join((context or question).casefold().split())
    if _DECLINE.fullmatch(current.rstrip(".!? ")) or cancels_personal_input(current):
        return CANCEL_HINT
    value = " ".join(f"{question} {context or ''}".casefold().replace("ё", "е").split())
    if contains_contact(value):
        return PRIVACY_HINT
    if requests_unwanted_contact(question, context):
        return BOUNDARY_HINT
    if _ACCOUNT.search(value):
        return ACCOUNT_HINT
    return None


async def answer_love_hint(message: Message, state: FSMContext, hint: str) -> None:
    if hint == CANCEL_HINT:
        # Cancel the question and invalidate any outstanding consent / route buttons.
        await state.clear()
        await show_home(message, state, text=hint)
        return
    await message.answer(hint)
