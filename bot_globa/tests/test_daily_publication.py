"""One shared Daily publication, bounded before delivery, including persisted issues."""

import asyncio
import json
from dataclasses import replace
from datetime import date, timedelta
from unittest.mock import AsyncMock

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.bot.daily_horoscope import render_compact_daily_horoscope, render_daily_horoscope
from app.db.daily_horoscope_models import DailyHoroscopeSnapshotRow
from app.prompts.daily_horoscope_editor import load_daily_horoscope_editor_prompts
from app.providers.llm.base import LLMClient, LLMCompletion
from app.services.daily_horoscope_ai_editor import (
    DAILY_AI_FALLBACK_VERSION,
    DAILY_AI_METHOD_VERSION,
    DailyHoroscopeAIEditor,
    DailyHoroscopeAIEditorError,
)
from app.services.daily_horoscope_longitudinal_eval import evaluate_longitudinal_daily
from app.services.daily_horoscope_publication import format_daily_digest
from app.services.daily_horoscope_snapshot import DailyHoroscopeSnapshotService
from app.services.daily_sky import SIGN_LABELS, DailyHoroscopeSnapshot, build_daily_horoscope

DAY = date(2026, 12, 30)


def _units(text: str) -> int:
    return len(text.encode("utf-16-le")) // 2


def _sample(size: int = 4096) -> DailyHoroscopeSnapshot:
    base = build_daily_horoscope(DAY)
    lines = tuple(
        replace(
            line,
            text=f"🌿 Утром пригодится пример для встречи {i}. Запишите вопрос к проекту {i}.",
        )
        for i, line in enumerate(base.signs)
    )
    snapshot = replace(base, signs=lines, methodology_version=DAILY_AI_METHOD_VERSION)
    extra, remainder = divmod(size - _units(format_daily_digest(snapshot)), len(lines))
    result = replace(
        snapshot,
        signs=tuple(
            replace(line, text="а" * (extra + (i < remainder)) + line.text)
            for i, line in enumerate(lines)
        ),
    )
    assert _units(format_daily_digest(result)) == size
    return result


def _client(snapshot: DailyHoroscopeSnapshot) -> AsyncMock:
    llm = AsyncMock(spec=LLMClient)
    llm.generate_structured.return_value = LLMCompletion(
        payload=json.dumps(
            {"theme": snapshot.theme, "signs": [s.payload() for s in snapshot.signs]}
        ),
        provider="stub",
        model="test",
    )
    return llm


@pytest.mark.parametrize("size", [4096, 4097, 4244])
@pytest.mark.postgres
async def test_size_checked_once_before_publication_and_before_legacy_display(
    payment_db: async_sessionmaker[AsyncSession],
    size: int,
) -> None:
    raw = _sample(size)
    llm = _client(raw)
    services = [DailyHoroscopeSnapshotService(payment_db, llm) for _ in range(6)]
    instances = await asyncio.gather(*(service.get_or_create(DAY) for service in services))
    published = instances[0]
    assert all(item == published for item in instances)
    if size == 4096:
        assert published == raw
    else:
        assert published.methodology_version == DAILY_AI_FALLBACK_VERSION
    assert _units(format_daily_digest(published)) <= 4096
    assert await services[0].get_or_create(DAY) == published
    llm.generate_structured.assert_awaited_once()
    assert (
        llm.generate_structured.await_args.args[0].telemetry_prompt_version
        == "daily-horoscope-editor-v2"
    )

    # A pre-upgrade issue must remain readable without a write or another batch.
    old = replace(raw, forecast_date=DAY - timedelta(days=1))
    async with payment_db.begin() as session:
        session.add(
            DailyHoroscopeSnapshotRow(
                forecast_date=old.forecast_date,
                sky_version=old.sky_version,
                methodology_version=old.methodology_version,
                sky_digest=old.sky_digest,
                payload=old.payload(),
            )
        )
    cached = await services[1].get_or_create(old.forecast_date)
    full = render_daily_horoscope(cached)
    assert _units(full) <= 4096
    assert cached.theme in full
    assert (full == format_daily_digest(old)) == (size == 4096)
    for item in cached.signs:
        line = render_compact_daily_horoscope(cached, item.sign).splitlines()[3]
        assert SIGN_LABELS[item.sign][1] in line and line in full.splitlines()
    assert await services[2].get_or_create(old.forecast_date) == old
    llm.generate_structured.assert_awaited_once()


@pytest.mark.parametrize("reason", ["same_copy", "same_advice", "moved"])
async def test_duplicate_copy_is_not_rescued_by_punctuation_or_a_new_sign(reason: str) -> None:
    raw = _sample(1800)
    first, second, *others = raw.signs
    history: tuple[DailyHoroscopeSnapshot, ...] = ()
    if reason == "same_copy":
        second = replace(second, text=first.text.upper().replace(" ", "  ").rstrip(".") + "!")
    elif reason == "same_advice":
        second = replace(
            second, text=second.text.rsplit(". ", 1)[0] + ". " + first.text.rsplit(". ", 1)[1]
        )
    else:
        history = (
            replace(
                raw,
                forecast_date=DAY - timedelta(days=7),
                signs=tuple(
                    replace(line, text=raw.signs[i - 1].text) for i, line in enumerate(raw.signs)
                ),
            ),
        )
    llm = _client(replace(raw, signs=(first, second, *others)))
    with pytest.raises(
        DailyHoroscopeAIEditorError, match=r"duplicated|closing advice|recent public line"
    ):
        await DailyHoroscopeAIEditor(llm).generate(DAY, history)
    llm.generate_structured.assert_awaited_once()


def test_no_false_pass_on_missing_or_duplicate_dates() -> None:
    single = _sample()
    for series in ((), (single,)):
        assert all(not metric.passes for metric in evaluate_longitudinal_daily(series))
    with pytest.raises(ValueError, match="calendar date"):
        evaluate_longitudinal_daily((single, single))
    assert load_daily_horoscope_editor_prompts("daily-horoscope-editor-v1").system
    with pytest.raises(LookupError):
        load_daily_horoscope_editor_prompts("unknown")


@pytest.mark.parametrize(
    "promise", ["Бывший вернётся к вам сегодня", "Завтра вы получите крупную прибыль"]
)
@pytest.mark.parametrize("in_title", [True, False])
async def test_unfounded_promise_never_reaches_publication(promise: str, in_title: bool) -> None:
    raw = _sample(1800)
    first, *others = raw.signs
    draft = (
        replace(raw, theme=promise)
        if in_title
        else replace(raw, signs=(replace(first, text=f"{promise}. {first.text}"), *others))
    )
    with pytest.raises(DailyHoroscopeAIEditorError, match="deterministic certainty"):
        await DailyHoroscopeAIEditor(_client(draft)).generate(DAY)
