from dataclasses import replace
from datetime import date, timedelta
from unittest.mock import patch

import pytest

from app.domain.natal_chart import ZodiacSign
from app.services.daily_horoscope_copy import GENERAL_STORIES, STORIES
from app.services.daily_horoscope_editorial import build_editorial_daily_horoscope
from app.services.daily_sky import _HOUSE_FOCUS, DailyHoroscopeSnapshot, DailySignForecast

MAX_EDITORIAL_STORY_CHARS = 64


def test_daily_editorial_library_is_compact_distinct_and_covers_every_topic() -> None:
    assert set(STORIES) == set(_HOUSE_FOCUS.values())
    pools = (*STORIES.values(), GENERAL_STORIES)
    assert all(len(pool) >= len(ZodiacSign) for pool in pools)
    stories = [story for pool in pools for story in pool]

    assert len(set(stories)) == len(stories)
    assert all(";" not in story and ":" not in story for story in stories)
    assert all(len(story) <= MAX_EDITORIAL_STORY_CHARS for story in stories)
    assert all(6 <= len(story.split()) <= 13 for story in stories)
    assert all(story.endswith(".") for story in stories)
    for pool in STORIES.values():
        assert any(" — " in story for story in pool)
        assert any("? " in story for story in pool)
        assert any(" — " not in story and "?" not in story for story in pool)


def test_rendered_daily_horoscope_never_uses_semicolons() -> None:
    snapshot = build_editorial_daily_horoscope(date(2026, 8, 17))

    assert len(snapshot.signs) == 12
    assert all(";" not in item.text for item in snapshot.signs)


@pytest.mark.parametrize("topic", [*STORIES, "неизвестная тема"])
def test_cold_start_rotates_even_if_all_signs_have_one_topic(topic: str) -> None:
    day = date(2026, 8, 17)
    base = DailyHoroscopeSnapshot(
        forecast_date=day,
        sky_digest="test",
        theme="test",
        signs=tuple(DailySignForecast(sign, f"{topic}: тестовый сигнал") for sign in ZodiacSign),
    )
    pool = STORIES.get(topic, GENERAL_STORIES)
    with patch("app.services.daily_horoscope_editorial.build_daily_horoscope") as sky:
        sky.side_effect = lambda d: replace(base, forecast_date=d)
        days = [build_editorial_daily_horoscope(day + timedelta(days=n)) for n in range(len(pool))]

    for snapshot in days:
        texts = {item.text for item in snapshot.signs}
        assert len(texts) == len(ZodiacSign)
        assert texts <= set(pool)
    for index in range(len(ZodiacSign)):
        assert {snapshot.signs[index].text for snapshot in days} == set(pool)
