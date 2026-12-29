"""Select compact daily copy for each sign without changing its calculated topic."""

import re
from dataclasses import replace
from datetime import date

from app.domain.natal_chart import ZodiacSign
from app.services.daily_horoscope_copy import GENERAL_STORIES, STORIES
from app.services.daily_sky import (
    DailyHoroscopeSnapshot,
    DailySignForecast,
    build_daily_horoscope,
    publication_theme,
)

DAILY_EDITORIAL_METHOD_VERSION = "solar-sign-daily-v8"
DAILY_HISTORY_DAYS = 60


def _normalized(text: str) -> str:
    """Case, whitespace and punctuation alone do not make a forecast new."""

    return " ".join(re.findall(r"\w+", text.casefold()))


def build_editorial_daily_horoscope(
    forecast_date: date,
    history: tuple[DailyHoroscopeSnapshot, ...] = (),
) -> DailyHoroscopeSnapshot:
    """Use previously published lines from either the AI editor or the fallback."""

    base = build_daily_horoscope(forecast_date)
    last_seen: dict[ZodiacSign, dict[str, date]] = {sign: {} for sign in ZodiacSign}
    for prior in sorted(history, key=lambda item: item.forecast_date):
        if 0 < (forecast_date - prior.forecast_date).days <= DAILY_HISTORY_DAYS:
            for line in prior.signs:
                last_seen[line.sign][_normalized(line.text)] = prior.forecast_date

    used: set[str] = set()
    signs: list[DailySignForecast] = []
    for index, item in enumerate(base.signs):
        topic, separator, _signal = item.text.partition(": ")
        pool = STORIES.get(topic, GENERAL_STORIES) if separator else GENERAL_STORIES
        # Each pool has at least twelve distinct lines. Separate offsets keep every
        # sign rotating daily even with no history and one topic for all signs.
        start = (forecast_date.toordinal() + index) % len(pool)
        rotated = pool[start:] + pool[:start]
        # Stable ties favour the day's rotation. Exhausted pools reuse the oldest
        # available line for this sign, never a different topic or a prefixed copy.
        choice = min(
            (story for story in rotated if story not in used),
            key=lambda story: last_seen[item.sign].get(_normalized(story), date.min),
        )
        used.add(choice)
        signs.append(DailySignForecast(item.sign, choice))

    return replace(
        base,
        theme=publication_theme(base, base.theme, history),
        signs=tuple(signs),
        methodology_version=DAILY_EDITORIAL_METHOD_VERSION,
    )
