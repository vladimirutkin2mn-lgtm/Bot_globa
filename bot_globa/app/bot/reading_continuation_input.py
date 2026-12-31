"""Local checks before spending an included question or starting a new reading."""

import re

from aiogram.fsm.context import FSMContext
from aiogram.types import Message

from app.bot.love_intake import (
    ACCOUNT_HINT,
    BOUNDARY_HINT,
    CANCEL_HINT,
    PRIVACY_HINT,
    answer_love_hint,
    love_input_hint,
)
from app.bot.reading_update import UPDATE_MODE

SMALL_TALK = "Напишите, что изменилось или что вы хотите уточнить."
WITHOUT_CONTEXT = "Продолжим без предыдущих вопросов."
_DELETE_HINT = (
    "Ввод отменён. Данные не удалены. Управлять ими можно в /start → «Ещё» → "
    "«Приватность и удаление»."
)
_WITHOUT_CONTEXT = re.compile(
    r"\b(?:только по разбору|"
    r"(?:диалог\w*|переписк\w*|сообщени\w*|контекст\w*|истори[юи]|ответ\w*|вопрос\w*) "
    r"не (?:учитывай(?:те)?|используй(?:те)?|бери(?:те)? в расчет)|"
    r"(?:(?:^|ответь |ответьте |начать |продолжить |давай |пожалуйста )без |"
    r"не (?:надо |нужно )?(?:учитывай(?:те)?|учитывать|используй(?:те)?|"
    r"использовать|бер(?:и|ите) в расчет|принимай(?:те)? во внимание|нужен|"
    r"(?:опирайся|опирайтесь|опираться|ссылайся|ссылайтесь|ссылаться)"
    r" (?:больше |теперь )?на|"
    r"(?:исходи(?:те)?|исходить) из) )"
    r"(?:(?:наш\w*|предыдущ\w*|прошл\w*|стар\w*|ранн\w*|эт\w*|мо(?:[ийею]|их|им|ими)) ){0,3}"
    r"(?:диалог\w*|переписк\w*|вопрос\w*|сообщени\w*|ответ\w*|контекст\w*|уточнени\w*|"
    r"то что я (?:писал[аи]?|говорил[аи]?|спрашивал[аи]?) (?:раньше|ранее)|"
    r"истори[юи]|чат\w*|разговор\w*|обсуждени\w*|реплик\w*))\b"
)
# Keep the action separate from its object. Word order and politeness should
# not determine whether a request to keep a conversation private is honoured.
_PRIVATE_OBJECT = re.compile(
    r"\b(?:диалог\w*|разговор\w*|переписк\w*|истори[юия]|данны\w*|контекст\w*|"
    r"сообщени\w*|памят\w*|чат\w*|аккаунт\w*|профил\w*|текст\w*|информаци\w*|"
    r"вопрос\w*|ответ\w*|уточнени\w*|разбор\w*|запис\w*|нейросет\w*|ии|модел\w*)\b"
)
_NO_TRANSFER = re.compile(
    r"\b(?:не (?:разрешаю|даю согласия|соглас[еа]н\w*|хочу чтобы|позволяю)|"
    r"отзываю согласие|запрещаю|прекрати\w*|перестань\w*|"
    r"не (?:надо |нужно |смей |стоит |хочу |буд\w* |долж\w* )?"
    r"(?:\w+ ){0,2}(?:отправ\w*|переда\w*|перешл\w*|пересыл\w*|сохраня\w*|"
    r"храни\w*|запомина\w*|раскрыва\w*|показыва\w*|делись|использ\w*|обрабатыва\w*))\b"
)
# Ignore only the reported instruction, never a separate request to Numa.
_SPEAKER = r"(?:он|она|коллега|друг|подруга|сестра|брат|муж|жена)"
_REPORT_VERB = r"(?:попросил\w*|просил\w*|сказал\w*|запретил\w*)"
_REPORTED_REQUEST = re.compile(
    rf"\b(?:{_SPEAKER} {_REPORT_VERB}|{_REPORT_VERB} "
    r"(?:его|ее|ему|ей|их|им|мужа|жену|меня|мне|нас|нам)) "
    r"(?:никому |больше )?не (?:использовать|учитывать|опираться|ссылаться|"
    r"пересылать|передавать|отправлять|показывать|сохранять|хранить)\b"
)
# Only attributed speech is exempt. A quotation alone may be an instruction.
_QUOTED_SPEECH = re.compile(
    rf"(?:\b{_SPEAKER} (?:написала?|сказала?|ответила?)"
    r'\s*[:,]?\s*[«"„][^»"“\n]{1,240}[»"“]|'
    r'[«"„][^»"“\n]{1,240}[»"“]\s*[,—– -]*'
    rf"(?:написала?|сказала?|ответила?) {_SPEAKER}\b)"
)
_PRIVATE_STOP = (
    "Ввод отменён. Это сообщение и предыдущий диалог не отправлены модели. "
    "Управлять данными можно в /start → «Ещё» → «Приватность и удаление»."
)
# A direct command can include courtesy words. A reported request such as
# «Он просит удалить переписку» describes the user's situation.
_DELETE = re.compile(
    r"^(?:(?:я|а|как|где|мне|пожалуйста|можно|можешь|можете|вы|ты|ли|хочу|прошу|"
    r"нужно|надо|давай|помоги\w*|подскажи\w*|могу|теперь|тогда|сначала|срочно|"
    r"все|это|мой|мои|наш\w*|бот|нума|numa) ){0,8}"
    r"(?:удали(?:те|ть)?|сотри(?:те)?|стереть|убери(?:те)?|убрать|забудь(?:те)?|"
    r"забыть|очисти(?:те|ть)?)\b"
)
_ACK = re.compile(
    r"привет(?:ствую|ик)?|здравствуй(?:те)?|доброе утро|добрый (?:день|вечер)|"
    r"доброго дня|спокойной ночи|до свидания|пока|"
    r"(?:(?:сейчас|щас|подожди|подождите) )?(?:минутку|секунду|секундочку|момент)|"
    r"(?:(?:да|нет|ага|угу|ок(?:ей)?|ok(?:ay)?|спасибо|благодарю|ясно|понятно|понял[аи]?|"
    r"хорошо|ладно|отлично|супер|класс|верно|точно|согласна|согласен|все ясно|"
    r"разобрал[аи]?сь|теперь понятно|все понятно|спасибо большое|большое спасибо|"
    r"огромное спасибо|спасибо за (?:ответ|разбор|помощь|совет|подсказку)|"
    r"благодарю вас|спасибо вам)(?: |$)){1,5}"
)
_PAUSE = re.compile(
    r"(?:(?:ой|я|спасибо|извини(?:те)?|ладно|пока|хорошо) )*"
    r"(?:не туда(?: написал[аи]?| отправил[аи]?)?|ошиб(?:ся|лась)(?: чатом)?|"
    r"случайно(?: отправил[аи]?| нажал[аи]?)?|подумаю|(?:подумаю и )?(?:вернусь|напишу|"
    r"отвечу|спрошу|продолжим)(?: (?:потом|попозже|позже|завтра))?|"
    r"(?:больше )?вопросов (?:больше |пока )?нет|пока (?:хватит|все)|на этом все)"
)
_DAILY = re.compile(r"\b(?:рассыл\w*|уведомлени\w*|гороскоп\w*|доставк\w*)\b")
_DAILY_ACTION = re.compile(
    r"\b(?:включ\w*|отключ\w*|отпис\w*|отмен\w*|настро\w*|выключ\w*|"
    r"не (?:получ\w*|приш\w*|приход\w*|присылай\w*)|время|часовой пояс)\b"
)
_HISTORY = re.compile(
    r"\b(?:где|покаж\w*|найти|найди\w*|вернуться|открыть|посмотреть|прочитать)\b"
    r".{0,40}\b(?:разбор\w*|расклад\w*|истори[ию]|прошл\w* ответ\w*)\b"
)
_PRICE = re.compile(
    r"\b(?:сколько (?:стоит|стоят|звезд|рублей)|платн\w*|бесплатн\w*|цена|стоимость|"
    r"доплачив\w*|платить|заплатить|доплатить|нужны звезды)\b"
)
_PRICE_TARGET = re.compile(
    r"\b(?:это|здесь|у вас|вопрос\w*|уточнени\w*|разбор\w*|расклад\w*|сеанс\w*|"
    r"продолжени\w*|ответ\w*|подписк\w*|гороскоп\w*|таро|звезд\w*)\b"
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
    r"(?:отмен\w*|отключ\w*|включ\w*|провер\w*) автопродлени\w*|"
    r"баланс не (?:изменился|обновился)|"
    r"^(?:(?:у меня |с карты |почему |за что |оплатил[аи]? |я |уже |а )*"
    r"(?:(?:сняли|списали) (?:у меня )?деньги|деньги (?:списали|списались|сняли)))|"
    r"(?:вернуть|верните) деньги за (?:сеанс|разбор|подписку)|"
    r"(?:сеанс|разбор|подписка) не (?:открыл\w*|появил\w*|приш\w*|активир\w*|начисл\w*)|"
    r"(?:не (?:приш\w*|начисл\w*)|где(?: мой)?) "
    r"(?:(?:оплаченн|купленн)\w* )?(?:сеанс\w*|разбор\w*)|"
    r"(?:цена|стоимость|оплата|чек за|платеж за) (?:одного )?(?:разбора?|сеанса?|подписк[уи])|"
    r"сколько сто(?:ит|ят) (?:\d+ )?(?:сеанс\w*|подписк\w*|уточнени\w*|разбор\w*)|"
    r"купить (?:еще |один |мне )*(?:подписку|разбор)|"
    r"(?:купить|продлить|отменить|оплатить) (?:еще |один |мне )*(?:сеанс|подписку|разбор))\b"
)
# Separate a purchase or balance enquiry from a personal situation involving
# e.g. a massage session. Require both a product and a service intent.
_OTHER_SESSION = re.compile(
    r"\bсеанс\w* (?:у |по |с |в |на )?(?:(?:мо\w*|наш\w*|семейн\w*) ){0,2}"
    r"(?:массаж\w*|психолог\w*|психотерап\w*|терап\w*|кино\w*|врач\w*|салон\w*)\b"
)
_UNITS = re.compile(r"\b(?:сеанс\w*|разбор(?:а|ы|ов)?|расклад(?:а|ы|ов)?|вопрос\w*|уточнени\w*)\b")
_UNIT_ACTION = re.compile(
    r"\b(?:остат\w*|остал\w*|оста[юе]\w*|количеств\w*|число|баланс\w*|сколько|"
    r"(?:до|при)?куп\w*|покуп\w*|оплатить|приобрести|заказа\w*|оформи\w*|пополни\w*|добав\w*)\b"
)
_UNIT_REQUEST = re.compile(
    r"(?:(?:а|и|как|где|ли|у|в|на|из|за|по|тут|здесь|сейчас|мне|меня|я|мой|моих|мои|"
    r"нума|numa|еще|мож\w*|могу|хочу|бы|быть|пожалуйста|подскаж\w*|скаж\w*|"
    r"узна\w*|провери\w*|посмотр\w*|смотр\w*|покаж\w*|вид\w*|найти|увидеть|"
    r"доступн\w*|доп\w*|нов\w*|платн\w*|оплаченн\w*|купленн\w*|бесплатн\w*|"
    r"пакет\w*|один|одно|два|три|пять|пяти|несколько|пару|\d+|счет\w*|профил\w*|"
    r"кнопк\w*|запас\w*|нужн\w*|их|не|надо|остававш\w*|оставш\w*|"
    r"подписк\w*|бот\w*|всего|есть|сво\w*|неиспользованн\w*|личн\w*|"
    rf"{_UNITS.pattern}|{_UNIT_ACTION.pattern})(?: |$)){{1,18}}"
)
_LIMIT = re.compile(
    r"(?:а )?(?:сколько (?:еще )?осталось|"
    r"сколько (?:еще |мне |у меня |тут |здесь |осталось |остается |я |могу |можно |задать )*"
    r"(?:(?:(?:бесплатных|включенных) )?(?:(?:уточняющ\w* )?вопрос\w*|уточнени\w*)|"
    r"раз (?:еще )?(?:можно|я могу) (?:спросить|уточнить|задать вопрос))"
    r"(?: (?:еще |мне |у меня ){0,3}(?:осталось|остается))?(?: без доплаты)?|"
    r"можно (?:спросить|уточнить) еще|"
    r"(?:могу ли я |можно )?еще (?:задать вопрос|спросить|уточнить)|"
    r"(?:есть ли |остались ли |у меня (?:еще )?остались )"
    r"(?:у меня )?(?:еще )?(?:вопросы|уточнения))"
    r"(?: (?:в (?:этом )?(?:сеансе|разборе)|по этому разбору|"
    r"можно (?:еще )?задать|я (?:еще )?могу (?:еще )?задать|у меня))?"
)


def _words(text: str) -> str:
    return " ".join(re.findall(r"\w+", text.casefold().replace("ё", "е")))


def asks_remaining(text: str) -> bool:
    words = _words(text)
    # Keep this check identical during a free retry, a route choice and a paid turn.
    # Only standalone service requests count. A person may, for instance, ask
    # whether to make another attempt at repairing a relationship.
    return bool(
        _LIMIT.fullmatch(words)
        or re.fullmatch(
            r"(?:а )?(?:сколько (?:у меня |мне |еще |осталось |можно |раз )*"
            r"(?:уточнить|спросить|уточнений|вопросов)(?: осталось)?|"
            r"(?:можно (?:ли )?(?:мне )?|могу (?:ли )?я )еще "
            r"(?:спросить|уточнить|(?:задать )?один вопрос))",
            words,
        )
        or (
            re.search(r"\bпопыт(?:к\w*|ок)\b", words)
            and re.fullmatch(
                r"(?:(?:а|как|что|где|почему|у|меня|мне|с|ли|есть|еще|сколько|когда|точно|"
                r"вы|моя|мою|моей|мои|одна|одну|новая|снова|пожалуйста|бесплатн\w*|"
                r"верни(?:те)?|вернул\w*|вернут\w*|остал\w*|восстанов\w*|доступ\w*|"
                r"потрач\w*|потрат\w*|спис\w*|попытк\w*|попыток)(?: |$)){1,14}",
                words,
            )
        )
    )


def _privacy_request(text: str) -> str | None:
    value = _words(_QUOTED_SPEECH.sub(" ", text.casefold()))
    # A request may continue with a question. Do not pass either part to the model.
    private = _PRIVATE_OBJECT.search(value)
    if _DELETE.match(value) and (private or value.endswith((" все", " это"))):
        return _DELETE_HINT
    instructions = _REPORTED_REQUEST.sub(" ", re.sub(r"\bпожалуйста (?!без )", "", value))
    if _WITHOUT_CONTEXT.search(instructions):
        return WITHOUT_CONTEXT
    if (private and _NO_TRANSFER.search(instructions)) or value.startswith(
        ("отзываю согласие", "не передавай", "не отправляй в ии", "никому не пересылай")
    ):
        return _PRIVATE_STOP
    return None


def continuation_hint(text: str, message: Message) -> str | None:
    """Contact, cancellation and safety checks take precedence over service replies."""
    hint = love_input_hint(text, message)
    if hint and hint != ACCOUNT_HINT:
        return hint
    if request := _privacy_request(text):
        return request
    value = _words(text)
    if value in {"отмени уточнение", "отменить уточнение", "спасибо дальше не нужно"}:
        return CANCEL_HINT
    if _PAUSE.fullmatch(value):
        return CANCEL_HINT
    if value in {"учесть диалог", "учесть прошлый вопрос"}:
        return "Выбор не изменился. Для нового выбора откройте «Мои разборы»."
    if _DAILY.search(value) and _DAILY_ACTION.search(value):
        return "Откройте /start → «Гороскоп на сегодня» → «Настройки»."
    # A standalone count belongs to the current reading, even if the user
    # describes included questions as free. Let the handler inspect its quota.
    if _LIMIT.fullmatch(value):
        return None
    # A complete service question may precede another sentence. Never send
    # that combined message to the model or spend an included question on it.
    for clause in re.split(r"[.!?;\n]+", text):
        words = _words(clause)
        if _UNITS.search(words) and _UNIT_ACTION.search(words) and _UNIT_REQUEST.fullmatch(words):
            return ACCOUNT_HINT
    if _OTHER_SESSION.search(value):
        # Exclude just the outside service. A separate billing issue in the
        # same message must still stop the turn before reservation.
        value = _OTHER_SESSION.sub("встреча", value)
        hint = love_input_hint(value, message)
    if hint or _SUPPORT.fullmatch(value) or _ACCOUNT.search(value):
        return ACCOUNT_HINT
    if _HISTORY.search(value):
        return "Откройте /start → «Мои разборы». Там можно перечитать готовый ответ."
    if _PRICE.search(value) and _PRICE_TARGET.search(value):
        return ACCOUNT_HINT
    if not value or _ACK.fullmatch(value):
        return SMALL_TALK
    return None


async def answer_continuation_hint(message: Message, state: FSMContext, hint: str) -> None:
    if hint in (PRIVACY_HINT, BOUNDARY_HINT) and (request := _privacy_request(message.text or "")):
        # Still show the safety guidance. Apply an accompanying opt-out before
        # answering, even if that reply fails or the user reuses an old button.
        data = await state.get_data()
        if request != WITHOUT_CONTEXT:
            await state.clear()
        elif "include_session_context" in data:
            await state.update_data(include_session_context=False, context_action=None)
        elif data.get(UPDATE_MODE) == "with":
            await state.update_data({UPDATE_MODE: "fresh"})
    if hint in (_DELETE_HINT, _PRIVATE_STOP):
        # Never delete data based on free text. Discard the pending choice of context.
        await state.clear()
        await message.answer(hint)
        return
    await answer_love_hint(message, state, hint)
