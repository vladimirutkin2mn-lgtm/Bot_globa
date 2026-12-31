"""Select compact daily copy for each sign without changing its calculated topic."""

import re
from collections import Counter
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

DAILY_EDITORIAL_METHOD_VERSION = "solar-sign-daily-v9"
DAILY_HISTORY_DAYS = 60
_FALLBACK_THEME_DAYS = 28


def _normalized(text: str) -> str:
    """Case, whitespace and punctuation alone do not make a forecast new."""

    return " ".join(re.findall(r"\w+", text.casefold().replace("ё", "е")))


def _action_word(text: str) -> str:
    """Editorial tie-breaker on curated copy, never a reason to reject a forecast."""
    words = _normalized(text.rsplit(" — ", 1)[-1].rsplit("? ", 1)[-1]).split()
    return next(
        (
            word
            for word in words
            if len(word) > 4 and word.endswith(("йте", "ите", "ьте", "йтесь", "итесь", "ьтесь"))
        ),
        "",
    )


def _shape(text: str) -> str:
    return "question" if "?" in text else "dash" if " — " in text else "plain"


def build_editorial_daily_horoscope(
    forecast_date: date,
    history: tuple[DailyHoroscopeSnapshot, ...] = (),
) -> DailyHoroscopeSnapshot:
    """Use previously published lines from either the AI editor or the fallback."""

    base = build_daily_horoscope(forecast_date)
    last_seen: dict[ZodiacSign, dict[str, date]] = {sign: {} for sign in ZodiacSign}
    last_shared: dict[str, date] = {}
    actions: dict[ZodiacSign, dict[str, date]] = {sign: {} for sign in ZodiacSign}
    previous_shape: dict[ZodiacSign, str] = {}
    today: Counter[str] = Counter()
    for prior in sorted(history, key=lambda item: item.forecast_date):
        age = (forecast_date - prior.forecast_date).days
        if 0 < age <= DAILY_HISTORY_DAYS:
            for line in prior.signs:
                key = _normalized(line.text)
                last_seen[line.sign][key] = prior.forecast_date
                last_shared[key] = prior.forecast_date
                if age <= 7 and (action := _action_word(line.text)):
                    actions[line.sign][action] = prior.forecast_date
                if age == 1:
                    previous_shape[line.sign] = _shape(line.text)

    def priority(sign: ZodiacSign, text: str) -> tuple[date, bool, date, int, bool, date]:
        # Keep the original rotation on cold start. When alternatives exist,
        # avoid moving a recent line to another sign, then vary the action and form.
        key = _normalized(text)
        shared = last_shared.get(key, date.min)
        action = _action_word(text)
        return (
            last_seen[sign].get(key, date.min),
            (forecast_date - shared).days <= 7,
            actions[sign].get(action, date.min),
            today[action] if last_shared else 0,
            _shape(text) == previous_shape.get(sign),
            shared,
        )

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
            key=lambda story: priority(item.sign, story),
        )
        used.add(choice)
        today[_action_word(choice)] += 1
        signs.append(DailySignForecast(item.sign, choice))

    return replace(
        base,
        theme=publication_theme(base, base.theme, history, recall_days=_FALLBACK_THEME_DAYS),
        signs=tuple(signs),
        methodology_version=DAILY_EDITORIAL_METHOD_VERSION,
    )
