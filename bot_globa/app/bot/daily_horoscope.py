"""Daily horoscope copy rendered from one calculated sky snapshot per date."""

from dataclasses import replace
from datetime import date
from functools import lru_cache
from types import MappingProxyType

from app.domain.daily_horoscope import (
    DailyHoroscopeMode,
    DailyHoroscopePreferenceView,
    daily_horoscope_enabled,
    moscow_time_difference_for_timezone,
)
from app.domain.natal_chart import ZodiacSign
from app.services.daily_horoscope_editorial import build_editorial_daily_horoscope
from app.services.daily_horoscope_publication import fits_daily_message, format_daily_digest
from app.services.daily_sky import SIGN_LABELS, DailyHoroscopeSnapshot

MODE_CONFIRMATIONS = MappingProxyType(
    {
        DailyHoroscopeMode.MORNING: (
            "Готово. Гороскоп будет приходить каждый день в 08:00 по вашему времени."
        ),
        DailyHoroscopeMode.EVENING: (
            "Готово. Гороскоп будет приходить каждый день в 08:00 по вашему времени."
        ),
        DailyHoroscopeMode.ON_REQUEST: (
            "Готово. Ежедневная отправка отключена — гороскоп останется доступен здесь."
        ),
        DailyHoroscopeMode.DISABLED: (
            "Готово. Ежедневная отправка отключена — гороскоп останется доступен здесь."
        ),
    }
)

TIMEZONE_PROMPT = (
    "Разница с Москвой\n\n"
    "Напишите одним сообщением, на сколько часов ваше время отличается от московского.\n\n"
    "Москва — 0\n"
    "Екатеринбург — +2\n"
    "Калининград — -1\n\n"
    "Если разница меняется летом и зимой, обновите её здесь."
)

TIMEZONE_ERROR = (
    "Не получилось распознать разницу с Москвой. Отправьте целое число от -15 до +11, "
    "например: 0, +2 или -1."
)

DAILY_FEEDBACK_PROMPT = "🌙 Как прошёл ваш день?\n\nУдалось ли сегодня воспользоваться прогнозом?"
DAILY_FEEDBACK_THANKS = "Спасибо ✨ Это помогает делать ежедневные прогнозы полезнее."
DAILY_FEEDBACK_CLOSED = "Этот вопрос уже закрыт."


@lru_cache(maxsize=8)
def _snapshot(value: date | DailyHoroscopeSnapshot) -> DailyHoroscopeSnapshot:
    """Make legacy oversized issues readable in both views without rewriting them."""
    if isinstance(value, date):
        return build_editorial_daily_horoscope(value)
    if fits_daily_message(value):
        return value
    # An older issue can already be in storage. Preserve its published theme and
    # use complete short suggestions for the same date, never cut an instruction.
    compact = build_editorial_daily_horoscope(value.forecast_date)
    with_theme = replace(compact, theme=value.theme)
    return with_theme if fits_daily_message(with_theme) else compact


def render_daily_horoscope(value: date | DailyHoroscopeSnapshot) -> str:
    """Render one bounded digest shared by every user for the same calculated snapshot."""

    return format_daily_digest(_snapshot(value))


def render_compact_daily_horoscope(
    value: date | DailyHoroscopeSnapshot,
    zodiac_sign: ZodiacSign,
) -> str:
    """Render the selected solar sign first without creating or implying a natal profile."""

    snapshot = _snapshot(value)
    selected = next((item for item in snapshot.signs if item.sign is zodiac_sign), None)
    if selected is None:
        raise ValueError("daily horoscope snapshot does not contain the selected zodiac sign")
    emoji, name = SIGN_LABELS[zodiac_sign]
    return "\n".join(
        (
            f"Гороскоп на сегодня · {snapshot.forecast_date:%d.%m.%Y}",
            f"🌙 Тема дня: {snapshot.theme}.",
            "",
            f"{emoji} {name} — {selected.text}",
            "",
            "Это общий прогноз по знаку. Персональный прогноз отдельно использует натальную карту.",
        )
    )


def render_daily_settings(
    preference: DailyHoroscopePreferenceView, *, consent_required: bool = False
) -> str:
    """Render the saved delivery switch, sign and Moscow-relative clock in user language."""

    if not daily_horoscope_enabled(preference.mode):
        status = "отключена"
    elif preference.next_delivery_at is None:
        status = "не настроена"
    elif consent_required:
        status = "ожидает согласия"
    else:
        status = "включена"
    note = (
        "\n\nДля ежедневной отправки откройте и примите условия. "
        "Прогноз в меню доступен и без этого."
        if consent_required
        else ""
    )
    clock = "20:00" if preference.mode is DailyHoroscopeMode.EVENING else "08:00"
    feedback_status = "включён" if preference.feedback_enabled else "отключён"
    sign_status = "все знаки"
    if preference.zodiac_sign is not None:
        emoji, name = SIGN_LABELS[preference.zodiac_sign]
        sign_status = f"{emoji} {name}"
    difference = moscow_time_difference_for_timezone(preference.timezone)
    timezone_label = (
        _format_time_difference(difference)
        if difference is not None
        else f"сохранённый часовой пояс: {preference.timezone}"
    )
    return (
        "Настройки гороскопа\n\n"
        f"Знак: {sign_status}.\n"
        f"Ежедневная отправка: {status}.\n"
        f"Время отправки: {clock} по вашему времени.\n"
        f"Разница с Москвой: {timezone_label}.\n"
        f"Вечерний вопрос о прогнозе: {feedback_status}.{note}"
    )


def render_daily_feedback_settings(enabled: bool) -> str:
    """Explain the separate, optional evening usefulness prompt before opt-in."""

    status = "включён" if enabled else "отключён"
    return (
        "🌙 Вечерний вопрос\n\n"
        "Если включить, в 20:30 по вашему времени Numa коротко спросит, "
        "пригодился ли сегодняшний прогноз.\n\n"
        "Вопрос приходит только в дни, когда Numa прислал утренний гороскоп.\n\n"
        f"Сейчас: {status}."
    )


def render_timezone_saved(preference: DailyHoroscopePreferenceView) -> str:
    """Confirm a clock update without implying delivery is enabled after an opt-out."""

    difference = moscow_time_difference_for_timezone(preference.timezone)
    timezone_label = _format_time_difference(difference) if difference is not None else "сохранена"
    return f"Готово. Разница с Москвой — {timezone_label}."


def _format_time_difference(difference: int) -> str:
    if difference > 0:
        return f"+{difference} ч"
    if difference < 0:
        return f"−{abs(difference)} ч"
    return "0 ч"
