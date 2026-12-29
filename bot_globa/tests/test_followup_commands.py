"""Bot commands cannot spend a paid question or carry its one-use consent forward."""

import asyncio
import subprocess
import sys
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import pytest
from aiogram import Bot
from aiogram.fsm.context import FSMContext
from aiogram.fsm.storage.base import StorageKey
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import CallbackQuery, Chat, Message, User

from app.bot import core_handlers, home_question, reading_followup_handlers
from app.bot.followup_navigation import FollowUpNavigationMiddleware
from app.bot.main import close_dispatcher, create_dispatcher
from app.bot.states import ReadingFollowUpStates
from app.config import Settings
from app.services.onboarding import OnboardingStep
from app.services.reading_followup import ReadingFollowUpResultView, ReadingFollowUpStatus


def test_commands_exit_followup_without_using_a_question_or_reusing_permission() -> None:
    # The application's singleton routers can only be attached to one dispatcher.
    subprocess.run([sys.executable, "-m", "tests.test_followup_commands"], check=True, timeout=90)


async def _exercise_commands() -> None:
    settings = Settings()
    bot = Bot(settings.telegram_bot_token.get_secret_value())
    dp = create_dispatcher(settings, bot=bot)
    actor = User(id=42, first_name="Test", is_bot=False)
    owner = SimpleNamespace(id=uuid4(), privacy_status="active")
    onboarding = AsyncMock()
    onboarding.current_user.return_value = owner
    onboarding.start.return_value = (owner, OnboardingStep.COMPLETE)
    followups = AsyncMock()
    followups.ask.return_value = ReadingFollowUpResultView(ReadingFollowUpStatus.SUPERSEDED)
    state = FSMContext(MemoryStorage(), StorageKey(bot.id, actor.id, actor.id))
    try:
        with (
            patch.object(bot.session, "make_request", AsyncMock(side_effect=AssertionError("I/O"))),
            patch.object(Message, "answer", AsyncMock()),
            patch.object(core_handlers, "show_screen", AsyncMock()),
            patch.object(home_question, "show_screen", AsyncMock()) as home_screen,
            patch.object(reading_followup_handlers, "show_screen", AsyncMock()),
            patch.object(reading_followup_handlers, "show_thinking", AsyncMock()),
        ):
            for command in ("/start", "/privacy", "/unknown"):
                await state.set_state(ReadingFollowUpStates.waiting_for_question)
                await state.set_data(
                    {
                        "reading_id": str(uuid4()),
                        "include_session_context": True,
                        "expected_completed_at": datetime.now(UTC).isoformat(),
                    }
                )
                message = Message(
                    message_id=1,
                    date=datetime.now(UTC),
                    chat=Chat(id=actor.id, type="private"),
                    from_user=actor,
                    text=command,
                ).as_(bot)
                await dp.propagate_event(
                    "message",
                    message,
                    bot=bot,
                    state=state,
                    raw_state=await state.get_state(),
                    onboarding=onboarding,
                    privacy_retention_days=30,
                    billing_settings=settings,
                    reading_followups=followups,
                )
                followups.ask.assert_not_awaited()
                assert await state.get_state() != ReadingFollowUpStates.waiting_for_question.state
                data = await state.get_data()
                assert not data.get("include_session_context")
                assert "expected_completed_at" not in data
                if command == "/start":
                    onboarding.start.assert_awaited_once()
                    home_screen.assert_awaited_once()
                    assert data.get(home_question.HOME_QUESTION) is True
    finally:
        await close_dispatcher(dp)
        await bot.session.close()


@pytest.mark.parametrize(
    "target", ["menu:privacy", "privacy:menu", "privacy:cancel", "report:menu"]
)
async def test_navigation_drops_pending_permission_before_dispatch(target: str) -> None:
    actor = User(id=123, is_bot=False, first_name="Test")
    state = FSMContext(MemoryStorage(), StorageKey(42, actor.id, actor.id))
    await state.set_state(ReadingFollowUpStates.waiting_for_question)
    await state.set_data({"include_session_context": True, "reading_id": str(uuid4())})
    callback = CallbackQuery(id="test", chat_instance="private", from_user=actor, data=target)
    handler = AsyncMock()
    await FollowUpNavigationMiddleware()(
        handler, callback, {"state": state, "raw_state": await state.get_state()}
    )
    handler.assert_awaited_once_with(callback, {"state": state, "raw_state": None})
    assert await state.get_state() is None and not await state.get_data()


if __name__ == "__main__":
    asyncio.run(_exercise_commands())
