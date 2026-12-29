"""Explicit personal astrology in a free question, before a birth profile is requested."""

import re
from uuid import uuid4

from aiogram.fsm.context import FSMContext
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, Message

from app.bot.horoscope_flow import HOROSCOPE_TOPIC_LABELS
from app.bot.scene_media import Scene
from app.bot.screen import show_screen
from app.bot.states import IntakeStates

SCOPE_PREFIX = "oracle:forecast:"
SCOPE_CHOICE_KEY = "forecast_choice"
ROUTED_QUESTION = "routed_horoscope_question"
DRAFT_QUESTION_KEY = "personal_oracle_pending_question"
SCOPES = ("natal_profile", "day_forecast", "week_forecast", "month_forecast")
ASK_SCOPE = "ask_scope"

# A calendar word, zodiac sign or mention of an astrologer's job alone is not a request.
_NATAL = r"(?:натальн\w* карт\w*|наталк\w*|карт\w* рождения|асцендент\w*)"
_ASTRO = (
    rf"(?:{_NATAL}|гороскоп\w*|астропрогноз\w*|"
    r"астрологическ\w* (?:прогноз|разбор|карт)\w*|астрологи[яию]|"
    r"соляр(?:а|е|ом)?|(?:мои|личн\w*|планетарн\w*) транзит\w*|"
    r"(?:скажет|советует|подскажет) астролог|(?:хочу|спросить у|прогноз от) астролога|к астрологу)"
)
_EXPLICIT = re.compile(rf"\b{_ASTRO}\b")
_EXCLUDED = re.compile(
    rf"\b(?:без|не(?: хочу| нужно| надо| нужен| нужна| верю в| по)?|вместо) "
    rf"(?:(?:мо\w+|никак\w+|личн\w+|персональн\w+) )?{_ASTRO}\b|"
    rf"\b{_ASTRO} (?:мне )?не (?:нуж\w*|хочу|надо|интерес\w*)\b"
)
_SIGN = (
    r"(?:овен|овн\w*|телец|тельц\w*|близнец\w*|рак\w*|лев|льв\w*|дев(?:а|ы|ам|у|е|ой)?|"
    r"весы|весов|весам|весами|весах|скорпион\w*|стрелец|стрельц\w*|козерог\w*|водоле\w*|рыб\w*)"
)
_ZODIAC = re.compile(rf"\b{_SIGN}\b")
_STAR_FORECAST = re.compile(r"\b(?:по зв[её]здам|что (?:говорят )?зв[её]зды|прогноз по знаку)\b")
_GENERAL = re.compile(
    rf"\b(?:общий (?:гороскоп|прогноз)|обычный гороскоп|ежедневный гороскоп|для всех|по знаку|"
    rf"(?:для|у) (?:(?:знака|всех) )?{_SIGN}|гороскоп {_SIGN})\b|"
    r"^\W*(?:(?:покажи|дай|хочу|нужен|где|какой) )?(?:мне |мой )?гороскоп на сегодня\W*$"
)
_MENTION = re.compile(
    rf"\b(?:по гороскопу (?:мы|он|она)|по гороскопу (?:я )?{_SIGN}|"
    rf"(?<!у )(?<!для )(?<!всех ){_SIGN} по гороскопу)\b|"
    r"\b(?:работа\w*|стать|быть|учусь на|изуча\w*|курс\w*|професси\w*|знаком\w*|"
    r"прочита\w*|чита\w*|вер\w* в|пишу|приш[её]л|присла\w*) (?:по )?"
    r"(?:гороскоп\w*|астролог\w*)\b|\bастролог (?:сказал\w*|обещал\w*|предск[а-я]+)\b"
)
_NATAL_REQUEST = re.compile(rf"\b{_NATAL}\b")
_DAY = re.compile(r"\b(?:сегодня\w*|на (?:этот )?день|дневн\w+|ежедневн\w+)\b")
_WEEK = re.compile(r"\b(?:недел[яиюе]|еженедельн\w+|недельн\w+)\b")
_MONTH = re.compile(r"\b(?:месяц[ае]?|ежемесячн\w+|месячн\w+)\b")
_UNAVAILABLE = re.compile(
    r"\b(?:завтра|послезавтра|вчера|(?:следующ|прошл|будущ)\w* (?:недел|месяц)\w*|"
    r"через (?:неделю|месяц)|(?:7|семь) дней|"
    r"на (?:(?:этот|следующий|будущий) )?год|этой (?:осенью|зимой|весной)|этим летом)\b"
)
_ALTERNATIVES = {
    "tarot": (
        "Таро",
        re.compile(
            r"\b(?:таро|расклад\w*(?: (?:таро|на картах|по картам))?|"
            r"по картам|на картах|"
            r"(?:кинь|брось|раскинь|разложи|вытяни|покажи)(?:те)? (?:мне )?карт[ыу])\b"
        ),
    ),
    "love": ("Любовный оракул", re.compile(r"\bлюбовн\w+ оракул\w*\b")),
    "reflection": ("Внутренний разбор", re.compile(r"\bвнутренн\w* разбор\w*\b")),
}


_REJECT_BEFORE = re.compile(
    r"\b(?:без|вместо|не(?: хочу| нужно| надо| нужен| нужна| по| через| надо мне)?)"
    r"(?: (?:мне|никак\w*|гада(?:й|йте|ть)(?: на)?|гадан\w* на|"
    r"(?:разбор|расклад)\w*(?: на)?|карт\w*))? $"
)
_REJECT_AFTER = re.compile(r"^ (?:мне )?не (?:нуж\w*|хочу|надо|интерес\w*)\b")


def other_practices(value: str) -> tuple[str, ...]:
    """An excluded method must not become a second choice on the forecast screen."""
    return tuple(
        key
        for key, (_, pattern) in _ALTERNATIVES.items()
        if any(
            not _REJECT_BEFORE.search(value[max(0, match.start() - 55) : match.start()])
            and not _REJECT_AFTER.search(value[match.end() : match.end() + 40])
            for match in pattern.finditer(value)
        )
    )


def _sign_forecast(value: str) -> bool:
    return bool(_ZODIAC.search(value) and _STAR_FORECAST.search(value))


def astrology_scope(value: str, *, chosen: bool = False) -> str | None:
    """Return a supported current period or ask when the words do not identify one."""
    # Remove only the refused method. Another method in the same sentence can be wanted.
    value = _EXCLUDED.sub(" ", value)
    if not chosen and _sign_forecast(value):
        return ASK_SCOPE
    if not chosen and (not _EXPLICIT.search(value) or _MENTION.search(value)):
        return None
    if _UNAVAILABLE.search(value) or (
        not chosen and (_GENERAL.search(value) or other_practices(value))
    ):
        return ASK_SCOPE
    periods = [
        topic
        for pattern, topic in (
            (_DAY, "day_forecast"),
            (_WEEK, "week_forecast"),
            (_MONTH, "month_forecast"),
        )
        if pattern.search(value)
    ]
    if periods:
        if _NATAL_REQUEST.search(value) and re.search(r"\b(?:или|либо)\b", value):
            return ASK_SCOPE
        return periods[0] if len(periods) == 1 else ASK_SCOPE
    if _NATAL_REQUEST.search(value):
        return "natal_profile"
    return ASK_SCOPE


async def ask_scope(message: Message, state: FSMContext, question: str, *, chosen: bool) -> None:
    """Bind one choice to one draft. Callback data contains no question or user data."""
    token = uuid4().hex[:20]
    value = " ".join(question.casefold().split())
    others = () if chosen else other_practices(value)
    await state.clear()
    await state.update_data(
        {DRAFT_QUESTION_KEY: question, SCOPE_CHOICE_KEY: token, "forecast_options": list(others)}
    )
    await state.set_state(IntakeStates.waiting_for_conversation)
    public_daily = not chosen and bool(_GENERAL.search(value) or _sign_forecast(value))
    rows = [
        [InlineKeyboardButton(text=label, callback_data=f"{SCOPE_PREFIX}{token}:{topic}")]
        for topic, label in (
            ("natal_profile", HOROSCOPE_TOPIC_LABELS["natal_profile"]),
            ("day_forecast", "Личный на сегодня" if public_daily else "Сегодня"),
            ("week_forecast", "Эта неделя"),
            ("month_forecast", "Этот месяц"),
            *((key, _ALTERNATIVES[key][0]) for key in others),
        )
    ]
    prompt = "Выберите, как разобрать вопрос." if others else "Что посмотреть по вашей карте?"
    if public_daily:
        rows.insert(
            0, [InlineKeyboardButton(text="Сегодня для всех знаков", callback_data="daily:all")]
        )
        prompt = "Открыть общий гороскоп на сегодня или разобрать вопрос по личной карте?"
    rows.append([InlineKeyboardButton(text="← В главное меню", callback_data="menu:home")])
    await show_screen(
        message,
        Scene.QUESTION,
        f"🪐 {prompt}\n\nВопрос уже есть. Повторять его не нужно.",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
        state=state,
    )
