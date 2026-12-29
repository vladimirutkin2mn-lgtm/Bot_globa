"""Server-authored model inputs for the four personal day presets."""

from datetime import date
from types import MappingProxyType

PERSONAL_DAILY_FOCUS_QUESTIONS = MappingProxyType(
    {
        "love": "Что сегодня особенно важно учитывать в отношениях?",
        "work": "Что сегодня особенно важно учитывать в работе?",
        "money": "Что сегодня особенно важно учитывать в деньгах и финансовых решениях?",
        "general": "Что сегодня особенно важно учитывать в течение дня?",
    }
)


def is_dated_personal_day(topic: str) -> bool:
    """Accept only canonical daily anchors, even when a draft bypasses the use case."""

    scope, _, raw = topic.partition("__")
    if scope != "day_forecast":
        return False
    try:
        day = date.fromisoformat(raw.replace("_", "-"))
    except ValueError:
        return False
    return raw == day.isoformat().replace("-", "_")
