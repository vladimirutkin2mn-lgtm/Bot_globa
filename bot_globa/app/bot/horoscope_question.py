"""Explicit personal astrology in a free question, before a birth profile is requested."""

import re
from uuid import uuid4

from aiogram.fsm.context import FSMContext
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, Message

from app.bot.horoscope_flow import CURRENT_PERIOD_LABELS, HOROSCOPE_TOPIC_LABELS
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
# A personal forecast can also be a Tarot spread. Require an astrological
# cue or an explicit comparison before offering the calendar.
_PERSONAL_FORECAST = (
    r"(?:личный|персональный) прогноз"
    r"(?: на (?:(?:этот|эту) )?(?:сегодня|день|неделю|месяц))?"
)
_FORECAST_CHOICE = re.compile(
    rf"\b(?:таро,? (?:или|либо) {_PERSONAL_FORECAST}|"
    rf"{_PERSONAL_FORECAST},? (?:или|либо) таро)\b"
)
_ASTRO = (
    rf"(?:{_NATAL}|гороскоп\w*|астропрогноз\w*|"
    rf"{_PERSONAL_FORECAST} по зв[её]здам|"
    r"зв[её]зды по (?:моей )?дате рождения|"
    r"астрологическ\w* (?:прогноз|разбор|карт)\w*|астрологи[яию]|"
    r"соляр(?:а|е|ом)?|(?:мои|личн\w*|планетарн\w*) транзит\w*|"
    r"(?:скажет|советует|подскажет) астролог|(?:хочу|спросить у|прогноз от) астролога|к астрологу)"
)
_EXPLICIT = re.compile(rf"\b{_ASTRO}\b")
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
_PERIODS = ((_DAY, "day_forecast"), (_WEEK, "week_forecast"), (_MONTH, "month_forecast"))
_NEGATED_PERIOD = re.compile(r"\bне (?:на )?(?:(?:этот|эту) )?(?:сегодня|завтра|неделю|месяц),? а ")
_PERIOD_REPLY = re.compile(
    r"(?:тогда |давайте |давай )?(?:на )?(?:сегодня|(?:эта |эту )?недел[яю]|(?:этот )?месяц)"
    r"(?:,? пожалуйста)?[.!?…]*"
)

# The engine anchors forecasts to today's calendar boundaries. A rolling interval
# or a named month/season must never silently become this month or a natal profile.
_NAMED_PERIOD = (
    r"(?:весну|лето|осень|зиму|январь|февраль|март|апрель|май|июнь|июль|август|"
    r"сентябрь|октябрь|ноябрь|декабрь|год)"
)
_UNAVAILABLE = re.compile(
    r"\b(?:завтра|послезавтра|вчера|"
    r"(?:следующ|прошл|будущ|ближайш|предстоящ)\w* (?:недел|месяц)\w*|"
    r"через (?:неделю|месяц)|"
    r"(?:на |ближайшие |следующие |через )(?:\d{1,3}|две|два|три|четыре|семь|тридцать) "
    r"(?:дня|дней|недели|недель|месяца|месяцев)|(?:7|семь) дней|"
    r"в течение (?:ближайших )?(?:\d{1,3}|двух|тр[её]х|четыр[её]х|семи|тридцати) "
    r"(?:дней|недель|месяцев)|"
    rf"на (?:(?:эт|следующ|будущ|ближайш|предстоящ)\w* )?{_NAMED_PERIOD}|"
    r"этой (?:осенью|зимой|весной)|этим летом)\b"
)
_FORECAST_REQUEST = re.compile(
    r"\b(?:прогноз\w*|гороскоп\w*|астропрогноз\w*|жд[её]т|ждут|что будет|как пройд[её]т|"
    r"на (?:(?:этот|эту) )?(?:день|сегодня|неделю|месяц))\b"
)
_SEASON_OR_MONTH = re.compile(
    r"\b(?:зимой|весной|летом|осенью|в (?:январе|феврале|марте|апреле|мае|июне|июле|"
    r"августе|сентябре|октябре|ноябре|декабре))\b"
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


# Keep modifiers local to the refusal. A separate sentence or an infinitive
# after «не хочу» can be the user's actual question about a life decision.
_MODIFIERS = r"(?: (?:мне|меня|я|пока(?: что)?|сейчас|больше|уже|теперь)|,? пожалуйста,?){0,3}"
_REFUSAL_END = rf"{_MODIFIERS}(?=$|[.,!?…:;—–-]| (?:а|но|лучше|хочу|дай|дайте|составь(?:те)?)\b)"
_REJECT_BEFORE = re.compile(
    r"\b(?:без|вместо|отказываюсь от|никак(?:ого|их)|не(?: хочу| нужно| надо| нужен| нужна|"
    r" нужны| по| на| через| интересует| предлагай(?:те)?| используй(?:те)?)?)"
    rf"{_MODIFIERS}"
    r"(?: (?:никак\w*|гада(?:й|йте|ть)(?: на)?|гадан\w* на|"
    r"(?:разбор|расклад)\w*(?: на)?|карт\w*))? $"
)
_REFUSAL_AFTER_METHOD = (
    rf"{_MODIFIERS} не "
    r"(?:нуж\w*|хочу|надо|интерес\w*|предлагай(?:те)?|используй(?:те)?)"
    rf"{_REFUSAL_END}"
)
_REJECT_AFTER = re.compile(rf"^{_REFUSAL_AFTER_METHOD}")
_EXCLUDED = re.compile(
    rf"\b(?:без|не(?: хочу| нужно| надо| нужен| нужна| верю в| по)?|вместо){_MODIFIERS} "
    rf"(?:(?:мо\w+|никак\w+|личн\w+|персональн\w+) )?{_ASTRO}\b|"
    rf"\b{_ASTRO}\b{_REFUSAL_AFTER_METHOD}"
)
_DECLINE_FROM = re.compile(rf"^{_MODIFIERS} отказываюсь{_REFUSAL_END}")


def _refused(value: str, match: re.Match[str]) -> bool:
    before = value[max(0, match.start() - 96) : match.start()]
    after = value[match.end() : match.end() + 96]
    return bool(
        _REJECT_BEFORE.search(before)
        or _REJECT_AFTER.search(after)
        or (re.search(r"\bот $", before) and _DECLINE_FROM.search(after))
    )


def other_practices(value: str) -> tuple[str, ...]:
    """An excluded method must not become a second choice on the forecast screen."""
    declined = declined_practices(value)
    return tuple(
        key
        for key, (_, pattern) in _ALTERNATIVES.items()
        if key not in declined and pattern.search(value)
    )


def declined_practices(question: str) -> set[str]:
    """Keep explicit exclusions available after inferring a topic or resuming a draft."""
    value = " ".join(question.casefold().split())
    declined = {
        key
        for key, (_, pattern) in _ALTERNATIVES.items()
        if any(_refused(value, match) for match in pattern.finditer(value))
    }
    if _EXCLUDED.search(value) and not _EXPLICIT.search(_EXCLUDED.sub(" ", value)):
        declined.add("astro")
    return declined


def _sign_forecast(value: str) -> bool:
    return bool(_ZODIAC.search(value) and _STAR_FORECAST.search(value))


def period_reply(text: str) -> str | None:
    """Only a whole, unambiguous reply can resume a pending calendar choice."""
    value = " ".join(text.casefold().split())
    if not _PERIOD_REPLY.fullmatch(value):
        return None
    return next((topic for pattern, topic in _PERIODS if pattern.search(value)), None)


def _period_request(value: str) -> str:
    """Separate a requested period from context such as yesterday's meeting."""
    value = _NEGATED_PERIOD.sub("", value)
    focus = re.split(r"[.!?…] +", value.rstrip(".!?… "))[-1]
    if _FORECAST_REQUEST.search(focus) and (
        any(pattern.search(focus) for pattern, _ in _PERIODS)
        or _UNAVAILABLE.search(focus)
        or _SEASON_OR_MONTH.search(focus)
    ):
        return focus
    return value


def _unsupported(value: str) -> bool:
    return bool(
        _UNAVAILABLE.search(value)
        or (_SEASON_OR_MONTH.search(value) and _FORECAST_REQUEST.search(value))
    )


def astrology_scope(value: str, *, chosen: bool = False) -> str | None:
    """Return a supported current period or ask when the words do not identify one."""
    # Remove only the refused method. Another method in the same sentence can be wanted.
    value = _EXCLUDED.sub(" ", value)
    if not chosen and _sign_forecast(value):
        return ASK_SCOPE
    if not chosen and _FORECAST_CHOICE.search(value) and "tarot" in other_practices(value):
        return ASK_SCOPE
    if not chosen and (not _EXPLICIT.search(value) or _MENTION.search(value)):
        return None
    request = _period_request(value)
    if _unsupported(request) or (not chosen and (_GENERAL.search(value) or other_practices(value))):
        return ASK_SCOPE
    periods = [topic for pattern, topic in _PERIODS if pattern.search(request)]
    if periods:
        if _NATAL_REQUEST.search(value) and re.search(r"\b(?:или|либо)\b", value):
            return ASK_SCOPE
        return periods[0] if len(periods) == 1 else ASK_SCOPE
    if _NATAL_REQUEST.search(value):
        return "natal_profile"
    return ASK_SCOPE


def conflicts_with_scope(question: str, selected: str) -> bool:
    """Keep the selected topic unless the question itself requests another period."""
    value = _period_request(" ".join(question.casefold().split()))
    if _unsupported(value):
        # A past event can be context for a current forecast.
        return "вчера" not in value or bool(_FORECAST_REQUEST.search(value))
    if not _FORECAST_REQUEST.search(value):
        return False
    return any(pattern.search(value) and topic != selected for pattern, topic in _PERIODS)


async def ask_scope(message: Message, state: FSMContext, question: str, *, chosen: bool) -> None:
    """Bind one choice to one draft. Callback data contains no question or user data."""
    token = uuid4().hex[:20]
    value = " ".join(question.casefold().split())
    others = () if chosen else other_practices(value)
    await state.set_data(
        {DRAFT_QUESTION_KEY: question, SCOPE_CHOICE_KEY: token, "forecast_options": list(others)}
    )
    await state.set_state(IntakeStates.waiting_for_conversation)
    public_daily = not chosen and bool(_GENERAL.search(value) or _sign_forecast(value))
    rows = [
        [InlineKeyboardButton(text=label, callback_data=f"{SCOPE_PREFIX}{token}:{topic}")]
        for topic, label in (
            ("natal_profile", HOROSCOPE_TOPIC_LABELS["natal_profile"]),
            ("day_forecast", "Личный на сегодня" if public_daily else "Сегодня"),
            *CURRENT_PERIOD_LABELS.items(),
            *((key, _ALTERNATIVES[key][0]) for key in others),
        )
    ]
    if public_daily:
        rows.insert(
            0, [InlineKeyboardButton(text="Сегодня для всех знаков", callback_data="daily:all")]
        )
        prompt = "Открыть общий гороскоп на сегодня или разобрать вопрос по личной карте?"
    elif others:
        prompt = "Выберите, как разобрать вопрос."
    else:
        prompt = (
            ("На такой срок прогноза пока нет. " if _unsupported(_period_request(value)) else "")
            + "Можно разобрать натальную карту или выбрать прогноз на сегодня, "
            "текущую календарную неделю или месяц."
        )
    rows.append([InlineKeyboardButton(text="← В главное меню", callback_data="menu:home")])
    await show_screen(
        message,
        Scene.QUESTION,
        f"🪐 {prompt}\n\nВопрос уже есть. Повторять его не нужно.",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
        state=state,
    )
