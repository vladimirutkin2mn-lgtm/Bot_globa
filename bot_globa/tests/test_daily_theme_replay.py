"""Theme repetition is checked against published snapshots, not yesterday's calculation."""

import json
from dataclasses import replace
from datetime import date, timedelta
from unittest.mock import AsyncMock

import pytest

from app.domain.natal_chart import NatalAspectKind, ZodiacSign
from app.providers.llm.base import LLMClient, LLMCompletion
from app.services.daily_horoscope_ai_editor import DAILY_AI_METHOD_VERSION, DailyHoroscopeAIEditor
from app.services.daily_horoscope_editorial import build_editorial_daily_horoscope
from app.services.daily_sky import (
    _ASPECT_THEME_VARIANTS,
    _PUBLICATION_THEMES,
    build_daily_horoscope,
)

DAY = date(2026, 12, 27)
SQUARE = _ASPECT_THEME_VARIANTS[NatalAspectKind.SQUARE]


def test_fallback_rotates_december_square_theme_only_with_published_history() -> None:
    previous = build_editorial_daily_horoscope(DAY - timedelta(days=1))
    original = build_editorial_daily_horoscope(DAY)
    assert original.theme == previous.theme == "напряжение покажет, что пора изменить"
    result = build_editorial_daily_horoscope(DAY, (previous,))
    assert result.theme in SQUARE
    assert result.theme != previous.theme
    assert result.sky_digest == original.sky_digest
    # Isolate the headline: yesterday's sign copy influences today's selection.
    other_title = replace(previous, theme="другая тема для проверки")
    assert result.signs == build_editorial_daily_horoscope(DAY, (other_title,)).signs


def test_all_aspects_have_eight_distinct_short_themes() -> None:
    themes = [title for group in _PUBLICATION_THEMES for title in group]
    assert len(themes) == len(set(themes)) == 6 * 8
    assert all(20 <= len(title) <= 66 for title in themes)


def test_only_current_aspect_used_when_previous_seven_titles_already_taken() -> None:
    base = build_daily_horoscope(DAY)
    options = next(group for group in _PUBLICATION_THEMES if base.theme in group)
    assert options[:4] == SQUARE
    history = tuple(
        replace(base, theme=title, forecast_date=DAY - timedelta(days=i))
        for i, title in enumerate(options[:-1], start=1)
    )
    result = build_editorial_daily_horoscope(DAY, history)
    assert result.theme == options[-1]
    assert result == build_editorial_daily_horoscope(DAY, history[::-1])


@pytest.mark.parametrize("age", [0, 1, 7, 8])
async def test_repeated_ai_title_alone_keeps_valid_signs_and_one_call(age: int) -> None:
    title = "Время отложить второстепенное и собрать внимание"
    previous = replace(
        build_daily_horoscope(DAY - timedelta(days=age)),
        theme="ВРЕМЯ  отложить второстепенное, и собрать внимание!",
    )
    signs = [
        {
            "sign": sign.value,
            "text": (
                f"Ориентир для знака {sign.value} на день. "
                f"Перед разговором запишите вопрос для проекта {sign.value}."
            ),
        }
        for sign in ZodiacSign
    ]
    llm = AsyncMock(spec=LLMClient)
    llm.generate_structured.return_value = LLMCompletion(
        payload=json.dumps({"theme": title, "signs": signs}), provider="stub", model="test"
    )
    result = await DailyHoroscopeAIEditor(llm).generate(DAY, (previous,))

    llm.generate_structured.assert_awaited_once()
    assert result.methodology_version == DAILY_AI_METHOD_VERSION
    assert [item.payload() for item in result.signs] == signs
    if age in (1, 7):
        assert result.theme == build_daily_horoscope(DAY).theme
    else:
        assert result.theme == title
