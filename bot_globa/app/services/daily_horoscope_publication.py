"""The exact shared publication, including the wrapping text in the delivery budget."""

from app.services.daily_sky import SIGN_LABELS, DailyHoroscopeSnapshot

DAILY_MESSAGE_LIMIT = 4096


def format_daily_digest(snapshot: DailyHoroscopeSnapshot) -> str:
    lines = [
        f"Гороскоп на сегодня · {snapshot.forecast_date:%d.%m.%Y}",
        f"🌙 Тема дня: {snapshot.theme}.",
        "",
    ]
    for item in snapshot.signs:
        emoji, name = SIGN_LABELS[item.sign]
        lines.append(f"{emoji} {name} — {item.text}")
    lines.extend(("", "✨ Персональный прогноз: натальная карта + транзиты сегодня."))
    return "\n".join(lines)


def fits_daily_message(snapshot: DailyHoroscopeSnapshot) -> bool:
    """Use the same conservative UTF-16 budget as personal readings."""
    return len(format_daily_digest(snapshot).encode("utf-16-le")) <= DAILY_MESSAGE_LIMIT * 2
