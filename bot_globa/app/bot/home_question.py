"""Distinguish a request from account navigation on the private home screen."""

import re

from aiogram.filters import BaseFilter
from aiogram.fsm.context import FSMContext
from aiogram.types import Message

from app.bot import texts
from app.bot.keyboards import main_menu_keyboard
from app.bot.scene_media import Scene
from app.bot.screen import show_screen

HOME_QUESTION = "accept_question_from_home"

# A question mark alone is not permission to interpret account details as a reading.
_ACCOUNT = re.compile(
    r"@|://|(?:\d[\s()+.-]*){4}|\b(?:оплат\w*|заплат\w*|плат[её]ж\w*|подписк\w*|"
    r"возврат\w*|списа\w*|баланс\w*|чек\w*|квитанци\w*|телефон\w*|почт[аыеуой]|"
    r"реквизит\w*|адрес\w*|код\w*|(?:моих?|личны\w*|персональны\w*) данны\w*|"
    r"парол\w*|тариф\w*|сеанс\w*|номер\w*|банковск\w*|подтверждени\w*|"
    r"родил(?:ся|ась)|профил\w*|оператор\w*|аккаунт\w*|бот\w*|"
    r"уведомлени\w*|настройк\w*|настроить|удали\w*|отключи\w*|сколько стоит|"
    r"приложени\w*|сервис\w*|верн(?:уть|ите)\b.*деньг\w*|деньг\w*\b.*верн(?:уть|ите)|"
    r"не работает|техподдерж\w*|служб\w* поддержки|истори[юи] (?:моих )?вопросов|"
    r"не приш[её]л (?:мой )?(?:гороскоп|ответ|прогноз|расклад|разбор|результат)|"
    r"(?:гороскоп|ответ|прогноз|расклад|разбор|результат) не приш[её]л|"
    r"где (?:посмотреть |найти )?(?:мои |мой |свои )?(?:разбор\w*|истори\w*)|"
    r"автопродлен\w*|автоплат\w*|рассыл\w*|отписа\w*|поддержк\w* (?:бота|сервиса)|"
    r"(?:снял\w*|сняти\w*|снима\w*|удержа\w*|взял\w*|спиш\w*|сними\w*)"
    r".{0,45}(?:деньг\w*|денег|с карт\w*|со счет\w*|со счёт\w*)|"
    r"(?:с карт\w*|со сч[её]т\w*|деньг\w*).{0,40}(?:снял\w*|снима\w*|удержа\w*)|"
    r"(?:отмен\w*|прекрат\w*|останов\w*|отключ\w*) (?:мне )?(?:утренн\w* |ежедневн\w* )?"
    r"(?:гороскоп\w*|доставк\w*|отправк\w*|сообщени\w*)|"
    r"(?:что|о ч[её]м) я (?:уже |раньше |тебя |у тебя )?(?:спросил\w*|спрашивал\w*|писал\w*)|"
    r"напомни (?:мне )?(?:мой|мои|прошл\w*) (?:вопрос\w*|разбор\w*)|"
    r"как (?:мне )?(?:написать|обратиться) в поддержку|куда уходит (?:мой )?вопрос|"
    r"что ты умеешь|спасибо|благодарю|как дела|как ты|ты здесь|ты тут|ты меня слышишь)\b"
)
_METHOD = r"(?:таро|расклад\w*|прогноз\w*|гадать|гороскоп\w*|разбор\w*)"
_REFUSAL = (
    r"(?:(?:мне|меня|я) )?(?:больше |уже )?не "
    r"(?:нужен|нужн[оыа]|хочу|надо|интересу(?:ет|ют)|интерес(?:ен|ны|но|на))"
    r"(?: мне| меня)?"
)
# Match a standalone refusal. A request like «Не хочу Таро, хочу гороскоп»
# still contains an affirmative choice and belongs in the router.
_DECLINE = re.compile(rf"(?:{_REFUSAL}(?: (?:никак\w* )?{_METHOD})?|{_METHOD} {_REFUSAL})[.! ]*")
_REQUEST = re.compile(
    r"\b(?:стоит ли|ли мне|что (?:я|мне|меня|сейчас|сегодня|будет)|чего ждать|для меня|"
    r"ситуаци\w*|перестать|постоянно|каждый раз|опять|себ[ея]|сомнева\w*|волнуюсь|"
    r"почему (?:я|мне|меня|он|она|мы)|снова|психолог\w*|встреча\w*|конфликт\w*|"
    r"проект\w*|карьер\w*|руководител\w*|переговор\w*|повышени\w*|решиться|"
    r"вместе|в паре|свидани\w*|пишет мне|по мне|нравлюсь|ссор\w*|доверие|"
    r"прогноз\w*|астропрогноз\w*|зв[её]зд\w*|соляр\w*|асцендент\w*|транзит\w*|"
    r"карты|карт\w* рождения|наталк\w*|натальн\w*|"
    r"хочу (?:понять|разобрать\w*|узнать)|не (?:могу|знаю|понимаю)|"
    r"тревож\w*|боюсь|люб(?:овь|овн\w*|ви|овью)|люблю|любит|отношени\w*|выбрать|увол\w*|повторя\w*|"
    r"гороскоп\w*|астролог\w*|таро|расклад\w*|семь[яеию]|муж\w*|жен[аеыу]|"
    r"пар(?:ень|ня|нем|ню)|девушк\w*|бывш\w*|"
    r"поругал\w*|расста\w*|работ\w*|влюб\w*|выгора\w*|выбор|переез\w*|"
    r"как (?:мне|поступить|решиться|понять)|будем ли|чувств\w*|верн[её]тся|"
    r"мы с н\w+|он[а]? .{0,28}(?:пишет|отвеча\w*|пропал\w*|молчит)|между нами)\b"
)


def accepts_question(message: Message, *, home: bool) -> bool:
    """Explicit intake accepts free text. The menu additionally needs a personal cue."""

    value = " ".join((message.text or "").casefold().split())
    value = re.sub(r"^(?:спасибо|благодарю)[,!.]\s+(?=\w)", "", value)
    value = re.sub(r"\s+(?:спасибо|благодарю)[.!]*$", "", value)
    if (
        not value
        or value.startswith("/")
        or getattr(message, "forward_origin", None)
        or _ACCOUNT.search(value)
        or _DECLINE.fullmatch(value)
    ):
        return False
    if any(
        entity.type in {"bank_card", "phone_number", "email", "bot_command", "url", "text_link"}
        for entity in getattr(message, "entities", None) or ()
    ):
        return False
    if re.fullmatch(r"[\W_]*(?:привет|ок|окей|здравствуйте|да|нет|спасибо)?[\W_]*", value):
        return False
    if not home:
        return True
    words = len(value.split())
    return words > 1 and (_REQUEST.search(value) is not None or (words >= 4 and " или " in value))


async def show_home(message: Message, state: FSMContext) -> None:
    """Keep the neutral menu state. Only the latest home screen invites free input."""

    await show_screen(
        message, Scene.MAIN_MENU, texts.MAIN_MENU, reply_markup=main_menu_keyboard(), state=state
    )
    await state.update_data({HOME_QUESTION: True})


class HomeQuestionFilter(BaseFilter):
    async def __call__(self, message: Message, state: FSMContext) -> bool:
        return (
            accepts_question(message, home=True)
            and (await state.get_data()).get(HOME_QUESTION) is True
        )
