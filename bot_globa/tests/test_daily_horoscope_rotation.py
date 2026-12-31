"""The shared daily fallback must use the same history after editor failure."""

from collections import Counter
from dataclasses import replace
from datetime import date, timedelta
from itertools import pairwise
from unittest.mock import AsyncMock

from sqlalchemy.ext.asyncio import async_sessionmaker

from app.bot.daily_horoscope import render_daily_horoscope
from app.bot.scene_media import TELEGRAM_CAPTION_LIMIT
from app.domain.natal_chart import ZodiacSign
from app.providers.llm.base import LLMClient, LLMTimeoutError
from app.services.daily_horoscope_ai_editor import (
    DAILY_AI_FALLBACK_VERSION,
    DAILY_AI_METHOD_VERSION,
)
from app.services.daily_horoscope_copy import STORIES
from app.services.daily_horoscope_editorial import _action_word, build_editorial_daily_horoscope
from app.services.daily_horoscope_longitudinal_eval import evaluate_longitudinal_daily
from app.services.daily_horoscope_snapshot import DailyHoroscopeSnapshotService
from app.services.daily_sky import DailyHoroscopeSnapshot


async def test_timeout_uses_existing_history_without_another_model_call() -> None:
    day = date(2026, 12, 30)
    original = build_editorial_daily_horoscope(day)
    prior = replace(
        original,
        forecast_date=day - timedelta(days=60),
        methodology_version=DAILY_AI_METHOD_VERSION,
        signs=tuple(replace(item, text=item.text.upper().rstrip(".")) for item in original.signs),
    )
    llm = AsyncMock(spec=LLMClient)
    llm.generate_structured.side_effect = LLMTimeoutError()
    service = DailyHoroscopeSnapshotService(async_sessionmaker(), llm)

    result = await service._generate(day, (prior,))

    llm.generate_structured.assert_awaited_once()
    assert result.methodology_version == DAILY_AI_FALLBACK_VERSION
    assert result.theme == original.theme
    assert result.sky_digest == original.sky_digest
    assert all(a.text != b.text for a, b in zip(original.signs, result.signs, strict=True))


def test_only_prior_sixty_calendar_dates_count() -> None:
    day = date(2026, 12, 30)
    original = build_editorial_daily_horoscope(day)
    history = tuple(replace(original, forecast_date=day + timedelta(days=n)) for n in (-61, 0, 1))

    assert build_editorial_daily_horoscope(day, history) == original


def test_exhausted_topic_prefers_least_recently_seen_for_this_sign() -> None:
    day = date(2026, 12, 30)
    original = build_editorial_daily_horoscope(day)
    first = original.signs[0]
    pool = next(pool for pool in STORIES.values() if first.text in pool)

    def prior(days_ago: int, text: str) -> DailyHoroscopeSnapshot:
        return replace(
            original,
            forecast_date=day - timedelta(days=days_ago),
            signs=(replace(first, text=text), *original.signs[1:]),
        )

    history = tuple(prior(n, line) for n, line in enumerate(pool, start=2))
    # The oldest line also appeared yesterday. The second-oldest must win.
    history = (*history, prior(1, pool[-1]))
    selected = build_editorial_daily_horoscope(day, history)
    assert selected.signs[0].text == pool[-2]
    assert build_editorial_daily_horoscope(day, history[::-1]) == selected


def test_rolling_history_prevents_repeats_on_sixty_day_regression_window() -> None:
    start = date(2026, 11, 1)
    history: list[DailyHoroscopeSnapshot] = []
    for offset in range(60):
        day = start + timedelta(days=offset)
        snapshot = build_editorial_daily_horoscope(day, tuple(history))
        assert len({item.text for item in snapshot.signs}) == len(ZodiacSign)
        assert len(render_daily_horoscope(snapshot)) <= TELEGRAM_CAPTION_LIMIT
        recent = {line.text for issue in history[-7:] for line in issue.signs}
        assert recent.isdisjoint(item.text for item in snapshot.signs)
        history.append(snapshot)

    for metric in evaluate_longitudinal_daily(tuple(history)):
        assert metric.sample_days == 60
        assert metric.exact_duplicate_ratio == 0
        assert metric.passes


def test_fallback_avoids_moving_the_same_advice_to_another_sign() -> None:
    today = date(2026, 12, 27)
    expected = build_editorial_daily_horoscope(today)
    # Simulate all of today's first choices having appeared at different signs.
    shifted = tuple(
        replace(line, text=expected.signs[i - 1].text) for i, line in enumerate(expected.signs)
    )
    previous = replace(expected, forecast_date=today - timedelta(days=1), signs=shifted)
    actual = build_editorial_daily_horoscope(today, (previous,))
    assert {line.text for line in previous.signs}.isdisjoint(line.text for line in actual.signs)
    assert actual.sky_digest == expected.sky_digest


def test_warm_series_varies_actions_without_recycling_other_signs() -> None:
    start = date(2026, 11, 1)
    history: list[DailyHoroscopeSnapshot] = []
    for offset in range(-60, 60):
        issue = build_editorial_daily_horoscope(
            start + timedelta(days=offset), tuple(history[-60:])
        )
        if offset >= 0:
            previous = {item.text for day in history[-7:] for item in day.signs}
            assert previous.isdisjoint(line.text for line in issue.signs)
            assert len(render_daily_horoscope(issue)) <= TELEGRAM_CAPTION_LIMIT
        history.append(issue)
    window = history[-60:]
    assert len({issue.theme for issue in window}) >= 28
    # A verb is a lexical signal, not a semantic judgement. Allow isolated collisions.
    actions = [[_action_word(line.text) for line in issue.signs] for issue in window]
    assert all(all(day) for day in actions)
    adjacent = sum(
        left == right
        for yesterday, today in pairwise(actions)
        for left, right in zip(yesterday, today, strict=True)
    )
    assert adjacent <= 7  # at most 1% of the 708 same-sign transitions
    assert all(max(Counter(day).values()) < 3 for day in actions)
    assert all(item.passes for item in evaluate_longitudinal_daily(tuple(window)))
