"""Overlapping Telegram clicks must collapse across workers, not hide a failed send."""

import asyncio
from dataclasses import replace
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import pytest
from aiogram import Bot, Dispatcher
from aiogram.exceptions import TelegramNetworkError
from aiogram.fsm.context import FSMContext
from aiogram.fsm.storage.base import StorageKey
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.methods import SendMessage
from aiogram.types import CallbackQuery, Chat, Message, Update, User
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.bot import horoscope_handlers, persona_handlers, reading_unlock_guard
from app.bot.followup_navigation import FollowUpNavigationMiddleware
from app.bot.persona_flows import TAROT_FLOW
from app.bot.postgres_fsm import PostgresEventIsolation, PostgresFSMStorage
from app.bot.reading_return import DISPLAYED_READING
from app.bot.reading_unlock_guard import ReadingUnlockGuard, mark_full_delivered
from app.bot.scene_media import Scene
from app.config import Settings
from app.domain.reading_checkout_resume import ReadingCheckoutTarget
from app.services.horoscope_generation import HoroscopeGenerationStatus
from app.services.monetized_reading import MonetizedReadingStatus
from app.services.preview_entitlement import ReadingPreviewVisibility
from app.services.sensitive_content import AESGCMSensitiveContentCipher
from tests.test_persona_telegram import _outcome


def _click(data: str, index: int = 1, *, actor: int = 42) -> CallbackQuery:
    return CallbackQuery(
        id=str(index),
        chat_instance="private",
        from_user=User(id=actor, is_bot=False, first_name="Test"),
        message=Message(message_id=8, date=datetime.now(UTC), chat=Chat(id=actor, type="private")),
        data=data,
    )


@pytest.mark.postgres
@pytest.mark.parametrize("route", ["tarot", "astro"])
async def test_double_tap_after_partial_send_delivers_once_and_history_still_opens(
    payment_db: async_sessionmaker[AsyncSession], route: str
) -> None:
    settings = Settings()
    bot = Bot(settings.telegram_bot_token.get_secret_value())
    owner_id = uuid4()
    outcome = replace(_outcome(with_symbols=True), visibility=ReadingPreviewVisibility.FULL)
    target = f"{route}:unlock:{outcome.reading_id}"
    astro = SimpleNamespace(
        session=outcome.session,
        reading_id=outcome.reading_id,
        visibility=ReadingPreviewVisibility.FULL,
        generation=SimpleNamespace(
            status=HoroscopeGenerationStatus.COMPLETED, result=object(), facts=object()
        ),
    )
    use_case = AsyncMock()
    use_case.generate_existing_preview.return_value = astro if route == "astro" else outcome
    monetized = AsyncMock()
    monetized.unlock_full.return_value = SimpleNamespace(
        status=MonetizedReadingStatus.FULL_COMPLETED
    )
    memory = AsyncMock()
    memory.should_offer_consent.return_value = True
    bundle = SimpleNamespace(use_case=use_case, monetized=monetized, memory=memory)
    renderer = SimpleNamespace(
        render=lambda *_, session=None: SimpleNamespace(chunks=lambda: ("first", "last"))
    )
    onboarding = AsyncMock()
    onboarding.current_user.return_value = SimpleNamespace(id=owner_id)

    def worker() -> Dispatcher:
        dp = Dispatcher(
            storage=PostgresFSMStorage(payment_db, AESGCMSensitiveContentCipher("test-guard")),
            events_isolation=PostgresEventIsolation(payment_db.kw["bind"]),
        )
        dp.callback_query.outer_middleware(FollowUpNavigationMiddleware())
        dp.callback_query.outer_middleware(ReadingUnlockGuard())
        dp.include_router(
            horoscope_handlers.create_horoscope_router()
            if route == "astro"
            else persona_handlers.create_persona_router(TAROT_FLOW)
        )
        return dp

    workers = (worker(), worker())

    async def send(index: int, data: str = target) -> None:
        await workers[index % 2].feed_update(
            bot,
            Update(update_id=index, callback_query=_click(data, index)),
            onboarding=onboarding,
            billing_catalog=object(),
            billing_settings=settings,
            horoscope_monetized=monetized,
            horoscope_renderer=renderer,
            horoscope_use_case=use_case,
            oracle_memory=memory,
            reading_full_price_label="1",
            persona_readings={TAROT_FLOW.persona_code: bundle},
        )

    first = AsyncMock()
    last = AsyncMock(side_effect=[RuntimeError("not sent"), None, None])
    ack = AsyncMock()
    failed_offers: list[Scene] = []

    async def screen(message: Message, scene: Scene, text: str, **_: object) -> None:
        if scene is Scene.MEMORY_DISABLED:
            failed_offers.append(scene)
            raise TelegramNetworkError(
                method=SendMessage(chat_id=message.chat.id, text=text), message="offline"
            )

    try:
        with (
            patch.object(bot.session, "make_request", side_effect=AssertionError("I/O")),
            patch.object(CallbackQuery, "answer", ack),
            patch.object(Message, "answer", last),
            patch.object(persona_handlers, "show_screen", screen),
            patch.object(persona_handlers, "show_thinking", AsyncMock()),
            patch.object(persona_handlers, "answer_scene", first),
            patch.object(persona_handlers, "render_full", return_value=("first", "last")),
            patch.object(horoscope_handlers, "show_screen", screen),
            patch.object(horoscope_handlers, "send_artifact", first),
            patch.object(reading_unlock_guard, "time", return_value=100.0),
        ):
            with pytest.raises(RuntimeError, match="not sent"):
                await send(1)
            assert not failed_offers
            # An optional screen failure after the last part must not requeue the update.
            await asyncio.gather(send(2), send(3), send(4))
            assert len(failed_offers) == 1
            assert monetized.unlock_full.await_count == first.await_count == last.await_count == 2
            assert ack.await_count == 4
            state = workers[0].fsm.get_context(bot=bot, chat_id=42, user_id=42)
            assert await state.get_data() == {DISPLAYED_READING: str(outcome.reading_id)}
            await send(5, f"{route}:history:open:{outcome.reading_id}")
            assert first.await_count == last.await_count == 3
            assert monetized.unlock_full.await_count == 2
    finally:
        await bot.session.close()


async def test_durable_story_and_plain_buttons_share_one_short_private_window() -> None:
    state = FSMContext(MemoryStorage(), StorageKey(7, 42, 42))
    receipts = FSMContext(state.storage, replace(state.key, destiny="recent_unlocks"))
    uid = uuid4()
    story = ReadingCheckoutTarget(uid, "love_oracle", uuid4())
    guard = ReadingUnlockGuard()
    handle = AsyncMock()
    with (
        patch.object(CallbackQuery, "answer", AsyncMock()) as ack,
        patch.object(reading_unlock_guard, "time", return_value=10.0) as clock,
    ):
        await mark_full_delivered(state, uid)
        await state.clear()
        assert str(uid) not in str(await receipts.get_data())
        await guard(handle, _click(story.callback_data), {"state": state})
        ack.assert_awaited_once()
        handle.assert_not_awaited()
        await guard(handle, _click(f"love:unlock:{uuid4()}"), {"state": state})
        other = FSMContext(state.storage, StorageKey(7, 77, 77))
        await guard(handle, _click(story.callback_data, actor=77), {"state": other})
        assert handle.await_count == 2
        clock.return_value = 14.0
        await guard(handle, _click(f"love:unlock:{uid}"), {"state": state})
        assert handle.await_count == 3
        assert not await receipts.get_data()


async def test_receipts_are_bounded_and_storage_errors_cannot_lock_a_paid_reading() -> None:
    state = FSMContext(MemoryStorage(), StorageKey(7, 42, 42))
    receipts = FSMContext(state.storage, replace(state.key, destiny="recent_unlocks"))
    uid = uuid4()
    handle = AsyncMock()
    with patch.object(reading_unlock_guard, "time", return_value=100.0):
        for _ in range(15):
            await mark_full_delivered(state, uuid4())
        assert len(await receipts.get_data()) == 8
        with patch.object(state.storage, "set_data", side_effect=RuntimeError("write offline")):
            await mark_full_delivered(state, uid)
        with patch.object(state.storage, "get_data", side_effect=RuntimeError("read offline")):
            await ReadingUnlockGuard()(handle, _click(f"psy:unlock:{uid}"), {"state": state})
    handle.assert_awaited_once()
