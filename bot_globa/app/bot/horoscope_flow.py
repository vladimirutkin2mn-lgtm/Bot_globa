"""The astrologer's Telegram contract: copy, topics and birth-profile intake keyboards.

The astrologer reuses `ReadingFlow` for everything a reading persona shares — namespace,
result keyboards, history, crisis handoff — and adds the screens that only a birth-data
persona needs. Behavior lives in `app.bot.horoscope_handlers`.
"""

from collections.abc import Sequence
from datetime import datetime
from types import MappingProxyType

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from app.bot.persona_flow import MENU_BUTTON, PersonaFlowTexts, ReadingFlow
from app.bot.safety_intake import SafetyIntake
from app.bot.states import HoroscopeStates
from app.domain.horoscope import HoroscopeScope
from app.domain.horoscope_topic import HoroscopeTopic

NAMESPACE = "astro"

HOROSCOPE_TOPIC_LABELS = MappingProxyType(
    {
        "day_forecast": "☀️ Прогноз на сегодня",
        "natal_profile": "Натальная карта",
        "week_forecast": "Прогноз на неделю",
        "month_forecast": "Прогноз на месяц",
        "decision": "Выбор",
        "love": "Отношения",
    }
)
# New forecasts use calendar periods. Keep historical labels independent of today's date.
CURRENT_PERIOD_LABELS = MappingProxyType(
    {"week_forecast": "Эта неделя", "month_forecast": "Этот месяц"}
)
HOROSCOPE_TOPIC_EXAMPLES = MappingProxyType(
    {
        "day_forecast": "что в моей карте и сегодняшних транзитах полезно учитывать сегодня",
        "natal_profile": "какие мои сильные стороны и повторяющиеся темы видны в карте",
        "week_forecast": "на что обратить внимание на этой неделе в работе и отношениях",
        "month_forecast": "какие темы месяца стоит учитывать при планировании",
        "decision": "какие мои привычные реакции важно учесть перед решением",
        "love": "как мои привычные способы сближения проявляются в отношениях",
    }
)
_ASTROLOGY_MENU_TOPICS = (
    "natal_profile",
    "day_forecast",
    "week_forecast",
    "month_forecast",
)

# The second paragraph describes the offline provider, which is the default and what
# production runs. Configuring `opencage` sends the city name to a third party again and
# would make this copy untrue — restore the outbound-transfer disclosure if that happens.
CONSENT = (
    "Чтобы прогнозы стали именно вашими, Numa один раз рассчитает натальную карту. После этого "
    "прогнозы на день, неделю и месяц будут открываться без повторного ввода данных рождения.\n\n"
    "Для карты нужны дата и место рождения; время — если знаете. Место используется для расчёта "
    "координат и часового пояса. Данные хранятся в зашифрованном виде и их можно удалить в любой "
    "момент.\n\n"
    "Место ищется по справочнику внутри сервиса — данные о рождении никуда не передаются."
)
CONSENT_DECLINED = (
    "Без данных рождения натальную карту рассчитать нельзя. Остальные направления доступны "
    "из главного меню."
)

# The birth intake is the longest form in the product — four answers before the reading
# starts. Each screen says where it is in that sequence, because a form of unknown length
# is the one people abandon. The marker counts answered steps, so it never runs ahead of
# what actually happened.
INTAKE_STEPS = 4


def step_marker(answered: int) -> str:
    """Render the intake position as filled and remaining steps."""

    if not 0 <= answered < INTAKE_STEPS:
        raise ValueError("intake step is outside the birth profile sequence")
    return "✅" * answered + "⬜" + "▫️" * (INTAKE_STEPS - answered - 1)


def _step(answered: int, copy: str) -> str:
    return f"{step_marker(answered)}\n\n{copy}"


BIRTH_DATE_PROMPT = _step(
    0,
    "Создадим карту один раз — дальше повторно вводить данные не понадобится. "
    "Введите дату рождения в формате <code>ДД.ММ.ГГГГ</code>, например 12.07.1990.",
)
BIRTH_DATE_INVALID = _step(
    0, "Не удалось разобрать дату. Нужен формат <code>ДД.ММ.ГГГГ</code> и дата не в будущем."
)
BIRTH_PLACE_PROMPT = _step(
    1, "Введите город рождения. Если нужного города нет, выберите ближайший крупный."
)
BIRTH_PLACE_INVALID = _step(1, "Название города должно быть от 2 до 200 символов.")
BIRTH_PLACE_EMPTY = _step(
    1, "Ничего не нашлось. Попробуйте другое написание или ближайший крупный город."
)
BIRTH_PLACE_UNAVAILABLE = _step(1, "Поиск места сейчас недоступен. Попробуйте позже.")
BIRTH_TIME_PROMPT = _step(
    2,
    "Введите время рождения в формате <code>ЧЧ:ММ</code>. Без точного времени дома и "
    "асцендент не рассчитываются — тогда нажмите «Не знаю время».",
)
BIRTH_TIME_INVALID = _step(
    2, "Не удалось разобрать время. Нужен формат <code>ЧЧ:ММ</code>, например 14:30."
)
BIRTH_MOMENT_INVALID = _step(
    2, "Такого местного времени в этом часовом поясе не существует. Уточните время или место."
)
BIRTH_TIME_AMBIGUOUS = _step(
    2,
    "В эту ночь часы переводили назад, поэтому {clock} было дважды. От выбора зависят дома "
    "и асцендент — укажите, какой это был час.",
)
TIME_SUMMER_BUTTON = "{clock} — летнее время ({offset})"
TIME_WINTER_BUTTON = "{clock} — зимнее время ({offset})"
PROFILE_SAVED = (
    "✅" * INTAKE_STEPS + "\n\nДанные рождения сохранены. Выберите астрологический разбор."
)
PROFILE_MISSING = "Данные рождения не найдены. Заполните их заново."
PROFILE_TITLE = "Ваши данные рождения:"
PROFILE_DELETED = "Данные рождения и согласие удалены."
TIME_UNKNOWN_BUTTON = "Не знаю время"
CONSENT_ACCEPT_BUTTON = "Сохранить и продолжить"
CONSENT_DECLINE_BUTTON = "Не сейчас"
PROFILE_BUTTON = "Данные рождения"
PROFILE_EDIT_BUTTON = "Ввести заново"
PROFILE_DELETE_BUTTON = "Удалить данные рождения"

HOROSCOPE_FLOW = ReadingFlow(
    persona_code="astrologer",
    namespace=NAMESPACE,
    states=HoroscopeStates,
    topic_labels=HOROSCOPE_TOPIC_LABELS,
    topic_examples=HOROSCOPE_TOPIC_EXAMPLES,
    texts=PersonaFlowTexts(
        welcome=(
            "🪐 Астрология\n\nВыберите, что именно посмотреть по карте: «Натальная карта», "
            "«Прогноз на сегодня», «Эта неделя» или «Этот месяц». Вопросы об отношениях и "
            "выборе можно просто рассказать Numa из главного меню."
        ),
        processing=(
            "Вопрос принят. Фиксирую расчётные опоры и собираю разбор — обычно это "
            "занимает до 30 секунд."
        ),
        opening="Открываю сохранённый разбор…",
        already_processing="Этот разбор уже обрабатывается. Откройте его немного позже.",
        unavailable="Астролог временно недоступен. Начните новый разбор позже.",
        failed="Не удалось завершить разбор. Расчёт сохранён, поэтому попытку можно повторить.",
        history_title="Ваши последние готовые разборы:",
        history_empty="Готовых разборов пока нет.",
        history_fallback="Разбор",
        locked="Разбор готов. Откройте полный разбор за {price}.",
        unlock_failed="Не удалось открыть полный разбор. Списание отменено или возвращено.",
        unlock_button="Открыть полный разбор — {price}",
        new_button="Новый разбор",
    ),
)


def horoscope_safety_intake() -> SafetyIntake:
    return HOROSCOPE_FLOW.safety_intake()


def callback(*parts: str) -> str:
    return HOROSCOPE_FLOW.callback(*parts)


def consent_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text=CONSENT_ACCEPT_BUTTON,
                    callback_data=callback("consent", "grant"),
                )
            ],
            [
                InlineKeyboardButton(
                    text=CONSENT_DECLINE_BUTTON,
                    callback_data=callback("consent", "decline"),
                )
            ],
        ]
    )


def cancel_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text=MENU_BUTTON, callback_data=callback("cancel"))],
        ]
    )


def place_choice_keyboard(labels: Sequence[str]) -> InlineKeyboardMarkup:
    """Reference a candidate by index: a place label would not fit in 64 callback bytes."""
    rows = [
        [InlineKeyboardButton(text=label, callback_data=callback("place", "pick", str(index)))]
        for index, label in enumerate(labels)
    ]
    rows.append(
        [
            InlineKeyboardButton(
                text="← Назад к вводу города",
                callback_data=callback("place", "retry"),
            )
        ]
    )
    rows.append([InlineKeyboardButton(text=MENU_BUTTON, callback_data=callback("cancel"))])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def birth_time_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text=TIME_UNKNOWN_BUTTON,
                    callback_data=callback("time", "unknown"),
                )
            ],
            [
                InlineKeyboardButton(
                    text="← Назад к городу",
                    callback_data=callback("place", "retry"),
                )
            ],
            [InlineKeyboardButton(text=MENU_BUTTON, callback_data=callback("cancel"))],
        ]
    )


def format_offset(minutes: int) -> str:
    """Render a UTC offset the way a user reads it, not as a signed integer."""
    sign = "+" if minutes >= 0 else "−"
    hours, rest = divmod(abs(minutes), 60)
    return f"UTC{sign}{hours}" if rest == 0 else f"UTC{sign}{hours}:{rest:02d}"


def time_choice_keyboard(offsets: Sequence[int], clock: str) -> InlineKeyboardMarkup:
    """One button per repeated hour; the larger offset is the summer one."""
    ordered = sorted(offsets, reverse=True)
    templates = [TIME_SUMMER_BUTTON, TIME_WINTER_BUTTON]
    rows = [
        [
            InlineKeyboardButton(
                text=template.format(clock=clock, offset=format_offset(minutes)),
                callback_data=callback("offset", "pick", str(minutes)),
            )
        ]
        for template, minutes in zip(templates, ordered, strict=False)
    ]
    rows.append(
        [
            InlineKeyboardButton(
                text=TIME_UNKNOWN_BUTTON,
                callback_data=callback("time", "unknown"),
            )
        ]
    )
    rows.append(
        [
            InlineKeyboardButton(
                text="← Назад к городу",
                callback_data=callback("place", "retry"),
            )
        ]
    )
    rows.append([InlineKeyboardButton(text=MENU_BUTTON, callback_data=callback("cancel"))])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def profile_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text=PROFILE_EDIT_BUTTON,
                    callback_data=callback("profile", "edit"),
                )
            ],
            [
                InlineKeyboardButton(
                    text=PROFILE_DELETE_BUTTON,
                    callback_data=callback("profile", "delete"),
                )
            ],
            [InlineKeyboardButton(text=MENU_BUTTON, callback_data=callback("menu"))],
        ]
    )


def topics_keyboard() -> InlineKeyboardMarkup:
    """Expose astrology-native scopes while keeping legacy topic callbacks valid."""

    rows = [
        [
            InlineKeyboardButton(
                text=CURRENT_PERIOD_LABELS.get(topic, HOROSCOPE_TOPIC_LABELS[topic]),
                callback_data=callback("topic", topic),
            )
        ]
        for topic in _ASTROLOGY_MENU_TOPICS
    ]
    rows.append([InlineKeyboardButton(text=PROFILE_BUTTON, callback_data=callback("profile"))])
    rows.append([InlineKeyboardButton(text=MENU_BUTTON, callback_data=callback("menu"))])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def history_scope(topic: str) -> str | None:
    """A new question keeps the original scope, never a past forecast's date."""
    if topic in HOROSCOPE_TOPIC_LABELS:  # Legacy entries without an anchor.
        return topic
    try:
        return HoroscopeTopic.parse(topic).scope.value
    except ValueError:
        return None


def history_label(topic: str, created_at: datetime) -> str:
    """Label a saved forecast by its frozen period rather than the server date."""
    try:
        saved = HoroscopeTopic.parse(topic)
    except ValueError:
        saved = None
    if saved is not None and saved.reference_date is not None:
        start = saved.reference_date
        if saved.scope is HoroscopeScope.DAY_FORECAST:
            return f"Прогноз на день · {start:%d.%m.%Y}"
        if saved.scope is HoroscopeScope.WEEK_FORECAST:
            return f"Прогноз на неделю с {start:%d.%m.%Y}"
        if saved.scope is HoroscopeScope.MONTH_FORECAST:
            return f"Прогноз на месяц · {start:%m.%Y}"
    label = HOROSCOPE_TOPIC_LABELS.get(topic, HOROSCOPE_FLOW.texts.history_fallback)
    if topic == HoroscopeScope.DAY_FORECAST.value:
        label = "Прогноз на день"
    return f"{label} · {created_at:%d.%m.%Y}"
