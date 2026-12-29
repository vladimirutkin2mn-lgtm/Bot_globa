"""A date has a single shared snapshot, even if the upstream editor is unavailable."""

import asyncio
from dataclasses import replace
from datetime import date, timedelta
from unittest.mock import AsyncMock

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.db.daily_horoscope_models import DailyHoroscopeSnapshotRow
from app.providers.llm.base import LLMClient, LLMTimeoutError
from app.services.daily_horoscope_ai_editor import (
    DAILY_AI_FALLBACK_VERSION,
    DAILY_AI_METHOD_VERSION,
)
from app.services.daily_horoscope_editorial import build_editorial_daily_horoscope
from app.services.daily_horoscope_snapshot import DailyHoroscopeSnapshotService

pytestmark = pytest.mark.postgres


@pytest.mark.parametrize("source", [DAILY_AI_METHOD_VERSION, DAILY_AI_FALLBACK_VERSION])
async def test_concurrent_fallback_respects_published_lines_and_reuses_snapshot(
    payment_db: async_sessionmaker[AsyncSession], source: str
) -> None:
    day = date(2026, 12, 30)
    previous = day - timedelta(days=1)
    baseline = build_editorial_daily_horoscope(day)
    # Reproduce a stored digest that already used the first-choice lines for today.
    published = replace(
        build_editorial_daily_horoscope(previous),
        signs=baseline.signs,
        methodology_version=source,
    )
    async with payment_db.begin() as session:
        session.add(
            DailyHoroscopeSnapshotRow(
                forecast_date=previous,
                sky_digest=published.sky_digest,
                sky_version=published.sky_version,
                methodology_version=source,
                payload=published.payload(),
            )
        )

    llm = AsyncMock(spec=LLMClient)
    llm.generate_structured.side_effect = LLMTimeoutError()
    workers = [DailyHoroscopeSnapshotService(payment_db, llm) for _ in range(6)]
    assert await workers[0].get_or_create(previous) == published
    llm.generate_structured.assert_not_awaited()
    outputs = await asyncio.gather(*(w.get_or_create(day) for w in workers))
    current = outputs[0]
    assert all(item == current for item in outputs)
    assert current.methodology_version == DAILY_AI_FALLBACK_VERSION
    assert all(a.text != b.text for a, b in zip(current.signs, published.signs, strict=True))
    assert await DailyHoroscopeSnapshotService(payment_db, llm).get_or_create(day) == current
    llm.generate_structured.assert_awaited_once()
