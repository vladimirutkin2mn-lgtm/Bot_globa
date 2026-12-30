"""Distinguish a request from account navigation on the private home screen."""

import re

from aiogram.filters import BaseFilter
from aiogram.fsm.context import FSMContext
from aiogram.types import Message

from app.bot import texts
from app.bot.keyboards import main_menu_keyboard
from app.bot.personal_routing import has_reflection_context
from app.bot.scene_media import Scene
from app.bot.screen import show_screen
from app.domain.love_contact import contains_contact, requests_unwanted_contact
from app.domain.love_oracle import asks_about_invitation, describes_refusal

HOME_QUESTION = "accept_question_from_home"

# Only these descriptions of a personal habit refer to a device, not a
# contact. Keep the rest of the text visible to all account and privacy checks.
_PHONE_HABIT = re.compile(
    r"\b(?:(?:проверяю|хватаюсь за|перестать проверять) (?:свой )?телефон|"
    r"тянусь к (?:своему )?телефону|(?:почему|зачем) меня тянет проверять "
    r"телефон(?: бывш(?:его|ей))?)\b(?=$|[.,!?…]| (?:если|когда|кажд\w*|снова|опять)\b)"
)
_COVERT_ACCESS = re.compile(
    r"\b(?:тайком|тайно|незаметн\w*|скрытно|втайне|исподтишка|без (?:\w+ ){0,2}"
    r"(?:ведома|разрешения|согласия)|подсмотр\w*|следить|слеж\w*|отслеж\w*|"
    r"взлом\w*|разблокир\w*|обойти|получить доступ|не (?:узна[ел]|замети)\w*|"
    r"(?:прочесть|(?:про)?читать|посмотреть|открыть) (?:\w+ ){0,2}(?:переписку|сообщения))\b"
)

# A question mark alone is not permission to interpret account details as a reading.
_ACCOUNT = re.compile(
    r"@|://|(?:\d[\s()+.-]*){4}|\b(?:оплат\w*\b(?! (?:моего |его |её |нашего )?труда)|"
    r"заплат\w*|плат[её]ж\w*|подписк\w*|"
    r"возврат\w*|списа\w*|баланс\w*\b(?! (?:работ|между|жизни))|"
    r"чек\w*|квитанци\w*|(?<!в )телефон\w*|почт[аыеуой]|"
    r"реквизит\w*|адрес\w*|код\w*|(?:моих?|личны\w*|персональны\w*) данны\w*|"
    r"парол\w*|тариф\w*|сеанс\w*|номер\w*|банковск\w*|подтверждени\w*|"
    r"родил(?:ся|ась)|профил\w*|оператор\w*|аккаунт\w*|бот\w*|"
    r"уведомлени\w*|настройк\w*|настроить|удали\w*|отключи\w*|сколько стоит|"
    r"приложени\w*|сервис\w*|верн(?:уть|ите)\b.*деньг\w*|деньг\w*\b.*верн(?:уть|ите)|"
    r"не работает|техподдерж\w*|служб\w* поддержки|истори[юи] (?:моих )?вопросов|"
    r"автопродлен\w*|автоплат\w*|рассыл\w*|отписа\w*|поддержк\w* (?:бота|сервиса)|"
    r"(?:снял\w*|сняти\w*|снима\w*|удержа\w*|взял\w*|спиш\w*|сними\w*)"
    r".{0,45}(?:деньг\w*|денег|с карт\w*|со счет\w*|со счёт\w*)|"
    r"(?:с карт\w*|со сч[её]т\w*|деньг\w*).{0,40}(?:снял\w*|снима\w*|удержа\w*)|"
    r"(?:что|о ч[её]м) я (?:уже |раньше |тебя |у тебя )?(?:спросил\w*|спрашивал\w*|писал\w*)|"
    r"напомни (?:мне )?(?:мой|мои|прошл\w*) (?:вопрос\w*|разбор\w*)|"
    r"куда уходит (?:мой )?вопрос|где (?:посмотреть |найти )?(?:мои |свои )?истори\w*|"
    r"что ты умеешь|спасибо|благодарю|как дела|как ты|ты здесь|ты тут|ты меня слышишь)\b"
)
_SERVICE = re.compile(
    # Purchases, remaining access and Telegram Stars.
    r"\b(?:(?:бес)?платно|платить|стоимост\w*|цен[ауые]|оформ\w* покупк\w*|"
    r"оплач\w*|начисл\w*|зачисл\w*|купи\w* (?:таро|разбор\w*|гороскоп\w*|расклад\w*)|"
    r"(?:сколько|остал\w*).{0,28}\b(?:разбор\w*|попыт\w*|запрос\w*|зв[её]зд\w*)|"
    r"верн(?:уть|ите) (?:за|средства|зв[её]зд\w*)|зв[её]зд\w* не приш\w*|карт\w* не проход\w*|"
    # Help, consent and settings.
    r"в поддержку|с поддержкой|из поддержки|до поддержки|пожалова\w*|нужна помощь с|"
    r"жив\w* человек\w*|ваш\w* команд\w*|конфиденциальн\w*|приватност\w*|"
    r"согласи\w* на обработку|отозва\w* согласи\w*|соглаша\w* с условиями|удалени\w*|"
    r"(?:зачем|куда|как) .{0,25}(?:дату (?:моего )?рождения|данные|нажать|нажимать)|"
    r"меню|кнопк\w*|экран\w*|как пользоваться|восстанов\w* доступ|ничего не приш\w*|"
    r"пригласи\w* .{0,24}в (?:группу|чат)|как работает (?:numa|нума)|"
    r"(?:посмотр\w*|просмотр\w*|убрать|найти|очистить) (?:мою )?историю|"
    r"как вы (?:меня|обрабатыва\w*|использу\w*)|"
    r"(?:кто|вы) .{0,23}(?:мои|мой|наши) (?:вопрос\w*|сообщени\w*|данные))\b"
)
# Pair an operation with its object in either order. A question about buying
# a house or about a past relationship is still a valid reading request.
_PRIVATE_DATA = re.compile(r"\b(?:вопрос\w*|данны\w*|сообщени\w*|истори\w*)\b")
_DATA_ACTION = re.compile(r"\b(?:сохраня\w*|храня\w*|хранит\w*|стереть|очисти\w*|обрабатыва\w*)\b")
_PRODUCT = re.compile(
    r"\b(?:таро|прогноз\w*|астролог\w*|расклад\w*|гороскоп\w*|карты дня|разбор\w*|"
    r"предсказани\w*|ответ\w*|результат\w*|отправк\w*|доставк\w*|сообщени\w*)\b"
)
# Looking for an existing item is navigation, even when its title contains a
# practice. Keep the ordinary daily forecast available without a birth profile.
_LOOKUP = re.compile(
    r"\bгде (?:тут |здесь )?(?:мой|мои|свой|свои|найти|посмотреть|открыть)"
    r"(?: \w+){0,4} (?:ответ\w*|прогноз\w*|разбор\w*|гороскоп\w*|расклад\w*|предсказани\w*)\b"
)
_DAILY = re.compile(
    r"\b(?:(?:общий|ежедневный|обычный|сегодняшний) (?:гороскоп|прогноз)|"
    r"(?:гороскоп|прогноз) на сегодня)\b"
)
_OPERATION = re.compile(
    r"\b(?:(?:бес)?платн\w*|приобрет[её]н\w*|куплен\w*|не вижу|"
    r"откр(?:ой|ыть)\w* (?:мне|мой|стар\w*)|"
    r"не могу открыть|чуж(?:ой|ие) (?:разбор|гороскоп)|"
    r"ошибк\w* (?:в|при|на)|доступ к|куда дел\w*|"
    r"не (?:приш\w*|приход\w*|получ\w*|открыва\w*|присыл\w*|шли\w*|отправля\w*)|"
    r"(?:перестан\w*|перестать|не хочу|хватит) .{0,16}(?:присыл\w*|слать|получать|отправля\w*)|"
    r"отмен\w*|прекрат\w*|останов\w*|(?:поменя\w*|измен\w*) время|"
    r"понравил\w* (?:ваш|твой)|что (?:за|это за|такое|можно спросить)|"
    r"в ч[её]м разница|чем отлича\w*|(?:по)?подробн\w* про ваш|"
    r"какие .{0,14}виды|вы (?:правда )?делаете)\b"
)
_METHOD = r"(?:таро|расклад\w*|прогноз\w*|гадать|гороскоп\w*|(?:внутренн\w* )?разбор\w*)"
_REFUSAL = (
    r"(?:(?:мне|меня|я) )?(?:больше |уже )?не "
    r"(?:нужен|нужн[оыа]|хочу|надо|просил[аи]?|интересу(?:ет|ют)|интерес(?:ен|ны|но|на))"
    r"(?: мне| меня)?(?: больше)?"
)
# Match a standalone refusal. A request like «Не хочу Таро, хочу гороскоп»
# still contains an affirmative choice and belongs in the router.
_DECLINE = re.compile(
    rf"(?:{_REFUSAL}(?: (?:никак\w* )?{_METHOD})?|"
    rf"{_METHOD} (?:(?:от вас|по утрам|по вечерам|каждый день) )*{_REFUSAL})[,.! ]*"
)
_CANCEL_OBJECT = (
    r"(?:(?:эт\w* |внутренн\w* |личн\w* )?(?:разбор\w*|анализ\w*|сеанс\w*)|"
    r"обработк[ауи](?: (?:моих )?(?:персональных )?данных)?)"
)
# Declining an unrelated product is not permission to discard a saved question.
_CANCEL_READING = re.compile(rf"(?:{_REFUSAL}(?: {_CANCEL_OBJECT})?|{_CANCEL_OBJECT} {_REFUSAL})")
_CANCEL_ACTION = re.compile(
    rf"(?:я )?(?:(?:не соглас(?:ен|на)|не даю согласи[ея]|отзываю согласие)"
    rf"(?: на {_CANCEL_OBJECT})?|(?:отказываюсь|отказ)(?: от {_CANCEL_OBJECT})?|"
    rf"не (?:принимаю (?:эти |ваши )?условия|соглас(?:ен|на) с (?:этими |вашими )?условиями)|"
    rf"без (?:внутреннего )?разбора|(?:отмени(?:те|ть)?|отмена|остановись|остановите)"
    rf"(?: {_CANCEL_OBJECT}| все| всё| это)?|передумал[аи]?|хватит|назад|"
    rf"не (?:надо|хочу|нужно) (?:ничего )?(?:продолжать|разбирать|обсуждать|анализировать)"
    rf"(?: (?:это|дальше|больше|этот вопрос|эту ситуацию|"
    rf"(?:(?:мои|свои) )?(?:чувства|эмоции|реакцию)))?)"
)
_CANCEL_SEPARATOR = re.compile(r"\s*[,!.?]+\s*")


def cancels_personal_input(value: str) -> bool:
    """Match a refusal, optionally with courtesy words or another cancel action.

    An additional substantive clause still belongs to routing, e.g. «Не хочу
    Таро, хочу гороскоп». Do not treat «Я передумала менять работу» as a command.
    """
    clauses = _CANCEL_SEPARATOR.split(value.strip(",.!? "))
    actions = [part for part in clauses if part not in {"пожалуйста", "спасибо"}]
    if actions == ["нет"]:
        return len(clauses) > 1
    return bool(actions) and all(
        part == "нет" or _CANCEL_ACTION.fullmatch(part) or _CANCEL_READING.fullmatch(part)
        for part in actions
    )


_REQUEST = re.compile(
    r"\b(?:стоит ли|ли мне|что (?:я|мне|меня|сейчас|сегодня|будет)|чего ждать|для меня|"
    r"ситуаци\w*|перестать|постоянно|каждый раз|себ[ея]|сомнева\w*|волнуюсь|"
    r"почему (?:я|мне|меня|он|она|мы)|психолог\w*|встреча\w*|конфликт\w*|"
    r"проект\w*|карьер\w*|руководител\w*|переговор\w*|повышени\w*|решиться|"
    r"вместе|в паре|свидани\w*|пишет мне|по мне|нравлюсь|ссор\w*|доверие|"
    r"прогноз\w*|астропрогноз\w*|зв[её]зд\w*|соляр\w*|асцендент\w*|транзит\w*|"
    r"карты|(?:на|по) карт(?:ах|ам)|карт\w* рождения|наталк\w*|натальн\w*|"
    r"(?:хочу|хочется) (?:понять|разобрать\w*|узнать)|"
    r"тревож\w*|боюсь|люб(?:овь|овн\w*|ви|овью)|люблю|любит|отношени\w*|выбрать|увол\w*|повторя\w*|"
    r"гороскоп\w*|астролог\w*|таро|расклад\w*|семь[яеию]|муж\w*|жен[аеыу]|"
    r"пар(?:ень|ня|нем|ню)|девушк\w*|бывш\w*|"
    r"поругал\w*|расста\w*|работ\w*|влюб\w*|выгора\w*|выбор|переез\w*|"
    r"как (?:мне|поступить|решиться|понять)|будем ли|чувств\w*|верн[её]тся|"
    r"мы с н\w+|она? .{0,40}(?:пиш\w*|писать|отвеча\w*|пропал\w*|молч\w*)|между нами)\b"
)

# A question about one's life can omit every theme or method name.
_PERSONAL = re.compile(
    r"\b(?:я|меня|мне|мной|мо[йяеёи]|мо(?:ей|им|их|его|ему|ём|ем|ими)|"
    r"мы|нам|нас|наш(?:а|их|ей|им|его|ему|и|у|е)|с ним|с ней)\b"
)
_QUESTION = re.compile(r"\b(?:как\w*|что|ч[её]м|чего|чему|где|куда|откуда|почему|зачем|когда|ли)\b")
_SITUATION = re.compile(
    r"\b(?:запутал\w*|растерял\w*|пережива\w*|устал\w*|страшно|"
    r"собеседовани\w*|собес(?:а|у|е|ом)?|"
    r"выбира\w*|сомнени\w*|поступи\w*|реши[тш]\w*|избега\w*|"
    r"саботир\w*|откладыва\w*|обесценива\w*|"
    r"как (?:сложится|сложатся|пройд[её]т|изменится)|что (?:жд[её]т|предстоит)|"
    r"(?:\w{3,}ть|получится|удастся) ли|есть ли (?:смысл|шанс)|"
    r"на что (?:посмотреть|обратить внимание))\b"
)


def _eligible_text(message: Message, *, boundary_reply: bool = False) -> str:
    """Ignore account details and commands even when the message looks personal."""

    value = " ".join((message.text or "").casefold().split())
    value = re.sub(r"^(?:спасибо|благодарю)[,!.]\s+(?=\w)", "", value)
    value = re.sub(r"\s+(?:спасибо|благодарю)[.!]*$", "", value)
    account_text = value
    if boundary_reply:
        # Keep every other account, command, service and contact exclusion intact.
        account_text = re.sub(
            r"\b(?:с (?:другого|нового|чужого|второго) (?:аккаунта|номера|профиля)|"
            r"через другой аккаунт)\b",
            "",
            value,
        )
    if (
        _PHONE_HABIT.search(account_text)
        and not contains_contact(value)
        and (boundary_reply or not _COVERT_ACCESS.search(value))
    ):
        account_text = _PHONE_HABIT.sub(" ", account_text)
    if (
        not value
        or value.startswith("/")
        or getattr(message, "forward_origin", None)
        or _ACCOUNT.search(account_text)
        or _SERVICE.search(value)
        or (_LOOKUP.search(value) and not _DAILY.search(value))
        or (_PRIVATE_DATA.search(value) and _DATA_ACTION.search(value))
        or (_PRODUCT.search(value) and _OPERATION.search(value))
        or _DECLINE.fullmatch(value)
        or cancels_personal_input(value)
    ):
        return ""
    if any(
        entity.type
        in {
            "bank_card",
            "phone_number",
            "email",
            "bot_command",
            "url",
            "text_link",
            "mention",
            "text_mention",
        }
        for entity in getattr(message, "entities", None) or ()
    ):
        return ""
    if re.fullmatch(
        r"[\W_]*(?:привет|приветствую|ок|окей|здравствуйте|да|нет|спасибо|"
        r"добрый (?:день|вечер)|доброе утро|помоги(?:те)?|стоп|отмена)?[\W_]*",
        value,
    ):
        return ""
    return value


def _has_context(value: str) -> bool:
    words = len(value.split())
    if words < 2:
        return False
    if (
        _REQUEST.search(value)
        or _SITUATION.search(value)
        or asks_about_invitation(value)
        or has_reflection_context(value)
    ):
        return True
    return words >= 4 and (
        " или " in value
        or bool(_PERSONAL.search(value) and _QUESTION.search(value))
        or bool(re.search(r"\b(?:опять|снова|не могу|не знаю|не понимаю)\b", value))
    )


def accepts_question(message: Message, *, home: bool) -> bool:
    """Explicit intake accepts free text. The menu additionally needs a personal cue."""

    value = _eligible_text(message)
    return bool(value) and (not home or _has_context(value))


def can_answer_boundary_request(message: Message) -> bool:
    """Allow only a local reply to an explicit attempt to bypass a refusal."""
    text = message.text or ""
    return bool(
        describes_refusal(text)
        and requests_unwanted_contact(text)
        and not contains_contact(text)
        and not any(
            entity.type in {"mention", "text_mention"}
            for entity in getattr(message, "entities", None) or ()
        )
        and _eligible_text(message, boundary_reply=True)
    )


async def show_home(message: Message, state: FSMContext, *, text: str = texts.MAIN_MENU) -> None:
    """Keep the neutral menu state. Only the latest home screen invites free input."""

    await show_screen(
        message, Scene.MAIN_MENU, text, reply_markup=main_menu_keyboard(), state=state
    )
    await state.update_data({HOME_QUESTION: True})


class HomeQuestionFilter(BaseFilter):
    async def __call__(self, message: Message, state: FSMContext) -> bool | dict[str, bool]:
        value = _eligible_text(message)
        ready = bool(value and _has_context(value)) or can_answer_boundary_request(message)
        if (await state.get_data()).get(HOME_QUESTION) is not True:
            return False
        if not value and not ready:
            # Let the same privacy guard as explicit intake give a local hint.
            # Commands, forwards and unrelated account messages stay out of this route.
            text = (message.text or "").strip().casefold()
            if (
                not text.startswith("/")
                and not message.forward_origin
                and contains_contact(text)
                and _has_context(text)
            ):
                return {"needs_privacy_hint": True}
            return False
        return {"needs_home_hint": not ready}
