"""Local checks before spending an included question or starting a new reading."""

import re

from aiogram.fsm.context import FSMContext
from aiogram.types import Message

from app.bot.love_intake import ACCOUNT_HINT, answer_love_hint, love_input_hint

SMALL_TALK = "Напишите, что изменилось или что вы хотите уточнить."
WITHOUT_CONTEXT = "Продолжим без предыдущих вопросов."
_DELETE_HINT = (
    "Ввод отменён. Данные не удалены. Управлять ими можно в /start → «Ещё» → "
    "«Приватность и удаление»."
)
_WITHOUT_CONTEXT = re.compile(
    r"(?:(?:я )?передумал[аи]? )?(?:пожалуйста )?(?:только по разбору|"
    r"(?:(?:начать |продолжить )?без |"
    r"не (?:учитывай(?:те)?|учитывать|используй(?:те)?|бери в расчет) )"
    r"(?:(?:наш\w*|предыдущ\w*|прошл\w*|эт\w*|мо[ийею]) ){0,2}"
    r"(?:диалог\w*|переписк\w*|вопрос\w*|сообщени\w*|контекст\w*|уточнени\w*|истори[юи]))\b"
)
_DELETE = re.compile(
    r"(?:пожалуйста )?(?:удали(?:те|ть)?|забудь(?:те)?|очисти(?:те|ть)?) "
    r"(?:(?:наш\w*|мо\w*|все|эт\w*|всю|весь) ){0,3}(?:диалог|переписку|историю|данные|"
    r"контекст|сообщения|память|чат|аккаунт|профиль|все)\b"
)
# Keep these checks narrower than the home screen. A follow-up may be a short
# answer or a personal question about prices, dates, work or paying for something.
_ACK = re.compile(
    r"(?:привет(?:ствую)?|здравствуйте|доброе утро|добрый (?:день|вечер)|"
    r"да|нет|ок(?:ей)?|ok(?:ay)?|ясно|понятно|понял[аи]?|хорошо|"
    r"(?:(?:да|нет|ок) )?(?:большое )?спасибо(?: большое| вам| за ответ)?|благодарю(?: вас)?)"
)
# A standalone support request is not the same as e.g. «Как оплатить учёбу?».
_SUPPORT = re.compile(
    r"(?:(?:как|где|куда|какой|покажи|узнать|проверить) )?(?:мне |у меня |мой )?"
    r"(?:баланс|чек|покупки|оплата|оплатить|купить|подписка|тарифы?|возврат)|"
    r"(?:подписка (?:активна|действует)|(?:активна ли|есть ли) (?:у меня )?подписка)|"
    r"(?:когда (?:закончится|истекает)|до какого числа) (?:моя )?подписка"
)
_ACCOUNT = re.compile(
    r"\b(?:(?:оплата не (?:прошла|пришла)|не (?:прошла|пришла) оплата)|"
    r"оплатил[аи]?(?: \w+){0,4} (?:нет доступа|доступа нет|доступ не появился)|"
    r"баланс не (?:изменился|обновился)|"
    r"(?:сняли|списали) (?:у меня )?деньги|деньги (?:списали|списались|сняли)|"
    r"(?:вернуть|верните) деньги за (?:сеанс|разбор)|"
    r"(?:не (?:приш\w*|начисл\w*)|где(?: мой)?) "
    r"(?:(?:оплаченн|купленн)\w* )?(?:сеанс\w*|разбор\w*)|"
    r"(?:цена|стоимость|оплата|чек за|платеж за) (?:одного )?(?:разбора?|сеанса?|подписк[уи])|"
    r"сколько сто(?:ит|ят) (?:\d+ )?(?:сеанс\w*|подписк\w*|уточнени\w*|разбор\w*)|"
    r"(?:купить|продлить|отменить|оплатить) (?:еще |один |мне )*(?:сеанс|подписку|разбор))\b"
)
_LIMIT = re.compile(
    r"(?:а )?(?:сколько (?:еще |мне |у меня |тут |здесь |осталось |остается )*"
    r"(?:(?:уточняющ\w* )?вопрос\w*|уточнени\w*|раз можно спросить)(?: (?:мне |у меня )?осталось)?|"
    r"можно (?:спросить|уточнить) еще|"
    r"(?:могу ли я |можно )?еще (?:задать вопрос|спросить|уточнить)|"
    r"(?:есть ли |остались ли |у меня (?:еще )?остались )"
    r"(?:у меня )?(?:еще )?(?:вопросы|уточнения))"
    r"(?: (?:в (?:этом )?сеансе|по этому разбору|можно задать|я могу задать|у меня))?"
)


def _words(text: str) -> str:
    return " ".join(re.findall(r"\w+", text.casefold().replace("ё", "е")))


def asks_remaining(text: str) -> bool:
    return bool(_LIMIT.fullmatch(_words(text)))


def continuation_hint(text: str, message: Message) -> str | None:
    """Contact, cancellation and safety checks take precedence over service replies."""
    if hint := love_input_hint(text, message):
        return hint
    value = _words(text)
    # A request may continue with a question. Do not pass either part to the model.
    if _DELETE.match(value):
        return _DELETE_HINT
    if _WITHOUT_CONTEXT.match(value):
        return WITHOUT_CONTEXT
    if value in {"учесть диалог", "учесть прошлый вопрос"}:
        return "Чтобы изменить выбор, используйте кнопку под вопросом."
    if _SUPPORT.fullmatch(value) or _ACCOUNT.search(value):
        return ACCOUNT_HINT
    if not value or _ACK.fullmatch(value):
        return SMALL_TALK
    return None


async def answer_continuation_hint(message: Message, state: FSMContext, hint: str) -> None:
    if hint == _DELETE_HINT:
        # Never delete data based on free text. Discard the pending choice of context.
        await state.clear()
        await message.answer(hint)
        return
    await answer_love_hint(message, state, hint)
