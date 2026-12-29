"""Run the real private routers in isolation without contacting Telegram or the model."""

import asyncio
import subprocess
import sys
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from uuid import uuid4

from aiogram import Bot
from aiogram.fsm.context import FSMContext
from aiogram.fsm.storage.base import StorageKey
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import CallbackQuery, Chat, Message, User

from app.bot.main import close_dispatcher, create_dispatcher
from app.bot.persona_handlers import PersonaReadingHandlers
from app.bot.personal_oracle_handlers import PENDING_QUESTION_KEY
from app.bot.reading_share_handlers import SHARE_LANDING
from app.bot.states import IntakeStates, OnboardingStates, TarotStates
from app.config import Settings
from app.providers.numa_product_analytics import ProductFunnelEvent, ProductSource
from app.services.onboarding import OnboardingStep
from tests.telegram_doubles import shown_texts
from tests.test_daily_horoscope_handlers import RecordingSession


def test_shared_insight_enters_question_intake_before_existing_drafts() -> None:
    # Dispatcher construction attaches the shared routers to a single parent.
    subprocess.run([sys.executable, "-m", __name__], check=True, timeout=90)


async def _exercise() -> None:
    settings = Settings()
    session = RecordingSession()
    bot = Bot(settings.telegram_bot_token.get_secret_value(), session=session)
    dp = create_dispatcher(settings, bot=bot)
    actor = User(id=42, is_bot=False, first_name="Test")
    state = FSMContext(MemoryStorage(), StorageKey(bot.id, actor.id, actor.id))
    recipient = SimpleNamespace(id=uuid4())
    onboarding, analytics, generate = AsyncMock(), AsyncMock(), AsyncMock()
    onboarding.current_user.return_value = recipient
    onboarding.start.return_value = recipient, OnboardingStep.CONSENT
    onboarding.analysis_allowed.return_value = False
    question = "Как решиться на смену работы?"

    async def send(text: str, *, click: bool = False, kind: str = "private") -> list[str]:
        message = Message(
            message_id=1,
            date=datetime.now(UTC),
            from_user=actor,
            chat=Chat(id=42 if kind == "private" else -100, type=kind),
            text=text,
        ).as_(bot)
        event = (
            CallbackQuery(
                id="click", chat_instance="test", from_user=actor, message=message, data=text
            ).as_(bot)
            if click
            else message
        )
        before = len(session.methods)
        await dp.propagate_event(
            "callback_query" if click else "message",
            event,
            **dict(
                dp.workflow_data,
                bot=bot,
                state=state,
                raw_state=await state.get_state(),
                privacy_retention_days=30,
                onboarding=onboarding,
                numa_product_analytics=analytics,
                oracle_analytics=AsyncMock(),
            ),
        )
        return shown_texts(session.methods[before:])

    try:
        with (
            patch("app.bot.rate_limit.FixedWindowRateLimiter.allow", return_value=True),
            patch.object(PersonaReadingHandlers, "_generate_new", generate),
        ):
            for kind in ("group", "supergroup"):
                assert SHARE_LANDING not in await send("/start share", kind=kind)
            onboarding.start.assert_not_awaited()
            analytics.track.assert_not_awaited()

            await state.set_state(TarotStates.waiting_for_question)
            await state.update_data(question="старый текст", personal_oracle_mode="love")
            assert SHARE_LANDING in await send("/start share")
            assert await state.get_state() == OnboardingStates.waiting_for_consent.state
            assert "question" not in await state.get_data()
            analytics.track.assert_awaited_once()
            assert analytics.track.await_args
            entry = analytics.track.await_args.kwargs
            assert entry["event"] is ProductFunnelEvent.RECIPIENT_ENTRY
            assert entry["attribution"].source is ProductSource.SHARED_INSIGHT
            assert entry["user_id"] == recipient.id

            await send(question)
            assert (await state.get_data())[PENDING_QUESTION_KEY] == question
            await send("oracle:route:work", click=True)
            generate.assert_not_awaited()
            onboarding.accept_consent.assert_not_awaited()
            assert (await state.get_data())[PENDING_QUESTION_KEY] == question
            await send("menu:more", click=True)
            assert await state.get_state() is None and not await state.get_data()
            await send("oracle:consent:auto", click=True)
            onboarding.accept_consent.assert_not_awaited()
            generate.assert_not_awaited()

            await send("/start share")
            await send(question)
            onboarding.analysis_allowed.return_value = True
            await send("oracle:consent:auto", click=True)
            onboarding.accept_consent.assert_awaited_once_with(actor.id)
            generate.assert_awaited_once()
            assert (await state.get_data())["question"] == question
            await send("oracle:consent:auto", click=True)
            onboarding.accept_consent.assert_awaited_once_with(actor.id)
            generate.assert_awaited_once()

            onboarding.start.return_value = recipient, OnboardingStep.COMPLETE
            await send("/start share")
            await send("/start share")
            assert await state.get_state() == IntakeStates.waiting_for_conversation.state
            generate.assert_awaited_once()
            await send(question)
            assert generate.await_count == 2
            await send("/start share")
            await send("menu:home", click=True)
            assert await state.get_state() is None
            ambiguous = "Что мне делать с отношениями?"
            for step, exit_action in (
                (OnboardingStep.CONSENT, "menu:more"),
                (OnboardingStep.COMPLETE, "/help"),
            ):
                onboarding.start.return_value = recipient, step
                await send("/start share")
                await send(ambiguous)
                if step is OnboardingStep.CONSENT:
                    await send("oracle:consent:auto", click=True)
                assert await state.get_state() == IntakeStates.waiting_for_conversation.state
                assert (await state.get_data())[PENDING_QUESTION_KEY] == ambiguous
                await send(exit_action, click=not exit_action.startswith("/"))
                assert PENDING_QUESTION_KEY not in await state.get_data()
                await send("oracle:route:work", click=True)
                assert generate.await_count == 2

            for exit_action in ("/start", "menu:more"):
                await state.set_state(OnboardingStates.waiting_for_consent)
                await state.update_data(personal_oracle_mode="astro")
                await send(exit_action, click=not exit_action.startswith("/"))
                assert "personal_oracle_mode" not in await state.get_data()

            for step in OnboardingStep:
                onboarding.start.return_value = recipient, step
                await send("/start share")
                assert await send("Я хочу покончить с собой")
                assert await state.get_state() is None and not await state.get_data()
            assert generate.await_count == 2
    finally:
        await close_dispatcher(dp)
        await bot.session.close()


if __name__ == "__main__":
    asyncio.run(_exercise())
