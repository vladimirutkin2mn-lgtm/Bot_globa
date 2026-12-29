"""Check the published theme across the Telegram picker and the public HTTP routes."""

from dataclasses import replace
from datetime import date
from unittest.mock import AsyncMock, patch

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.api.main import create_app
from app.bot.public_share_handlers import answer_daily_share_inline
from app.db.daily_horoscope_models import DailyHoroscopeSnapshotRow
from app.services.daily_horoscope_ai_editor import DAILY_AI_METHOD_VERSION
from app.services.daily_horoscope_editorial import build_editorial_daily_horoscope
from app.services.daily_horoscope_snapshot import DailyShareThemeReader
from app.services.daily_share_card import (
    daily_share_theme_hash,
    render_daily_share_card,
    render_daily_share_thumbnail,
)

DAY = date(2027, 3, 1)
THEME = "Один честный вопрос поможет прояснить планы на март"
type Sessions = async_sessionmaker[AsyncSession]


async def _publish(sessions: Sessions) -> None:
    baseline = build_editorial_daily_horoscope(DAY)
    assert baseline.theme != THEME
    snapshot = replace(baseline, theme=THEME, methodology_version=DAILY_AI_METHOD_VERSION)
    async with sessions.begin() as session:
        session.add(
            DailyHoroscopeSnapshotRow(
                forecast_date=DAY,
                sky_digest=snapshot.sky_digest,
                sky_version=snapshot.sky_version,
                methodology_version=snapshot.methodology_version,
                payload=snapshot.payload(),
            )
        )


@pytest.mark.postgres
async def test_telegram_and_http_serve_only_the_saved_public_theme(payment_db: Sessions) -> None:
    await _publish(payment_db)
    reader = DailyShareThemeReader(payment_db)
    query = AsyncMock()
    query.query = f"daily-v9:{DAY}"
    bot = AsyncMock()
    bot.get_me.return_value.username = "test_bot"
    app = create_app(engine=payment_db.kw["bind"])
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="https://numa.test"
    ) as client:
        await answer_daily_share_inline(query, bot, reader)
        query.answer.assert_awaited_once()
        (photo,) = query.answer.await_args.args[0]
        assert photo.description == THEME
        suffix = f"/public/share/numa-daily-v9/{DAY}/{daily_share_theme_hash(THEME)}"
        assert photo.photo_url.endswith(suffix + ".jpg")
        assert photo.thumbnail_url.endswith(suffix + "-thumb.jpg")
        assert THEME not in photo.id and len(photo.id.encode()) <= 64
        for url, render in (
            (photo.photo_url, render_daily_share_card),
            (photo.thumbnail_url, render_daily_share_thumbnail),
        ):
            response = await client.get(url, params={"theme": "unexpected"})
            assert response.status_code == 200 and response.headers["content-type"] == "image/jpeg"
            assert response.content == render(DAY, THEME)
            assert response.content != render(DAY)
            wrong = url.replace(daily_share_theme_hash(THEME), daily_share_theme_hash("other"))
            assert (await client.get(wrong)).status_code == 404
        async with payment_db.begin() as session:
            row = await session.get(DailyHoroscopeSnapshotRow, DAY)
            assert row is not None
            row.payload = {**row.payload, "sky_digest": "wrong-digest"}
        assert await reader.get(DAY) is None
        assert (await client.get(photo.photo_url)).status_code == 404


@pytest.mark.postgres
async def test_missing_snapshot_keeps_v8_thumbnail_and_never_generates(
    payment_db: Sessions,
) -> None:
    app = create_app(engine=payment_db.kw["bind"])
    reader = DailyShareThemeReader(payment_db)
    query = AsyncMock()
    query.query = f"daily-v8:{DAY}"
    bot = AsyncMock()
    bot.get_me.return_value.username = "test_bot"
    with patch(
        "app.services.daily_horoscope_snapshot.DailyHoroscopeSnapshotService.get_or_create"
    ) as generate:
        await answer_daily_share_inline(query, bot, reader)
        (photo,) = query.answer.await_args.args[0]
        assert query.answer.await_args.kwargs["cache_time"] < 86400
        assert photo.id == f"daily-v8-{DAY}"
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="https://numa.test"
        ) as client:
            assert (await client.get(photo.thumbnail_url)).content == render_daily_share_thumbnail(
                DAY
            )
            assert (await client.get(photo.photo_url)).content == render_daily_share_card(DAY)
            missing = f"/public/share/numa-daily-v9/{DAY}/{daily_share_theme_hash(THEME)}.jpg"
            assert (await client.get(missing)).status_code == 404
        generate.assert_not_called()
    async with payment_db() as session:
        assert await session.get(DailyHoroscopeSnapshotRow, DAY) is None


async def test_picker_database_error_is_not_cached_as_an_alternate_forecast() -> None:
    query = AsyncMock()
    query.query = f"daily-v9:{DAY}"
    reader = AsyncMock()
    reader.get.side_effect = SQLAlchemyError("unavailable")
    bot = AsyncMock()
    bot.get_me.return_value.username = "test_bot"
    await answer_daily_share_inline(query, bot, reader)
    query.answer.assert_awaited_once()
    assert query.answer.await_args.args[0] == []
    assert query.answer.await_args.kwargs["cache_time"] == 0
