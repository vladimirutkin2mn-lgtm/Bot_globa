"""A privacy hint must not consume a question, a consent or a paid turn."""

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
from aiogram.types import CallbackQuery, Chat, Message, MessageEntity, MessageOriginHiddenUser, User

from app.bot.consent import PERSONAL_ACCEPT
from app.bot.home_question import HOME_QUESTION
from app.bot.love_intake import (
    ACCOUNT_HINT,
    BOUNDARY_HINT,
    CANCEL_HINT,
    PRIVACY_HINT,
    love_input_hint,
)
from app.bot.main import close_dispatcher, create_dispatcher
from app.bot.persona_handlers import PersonaReadingHandlers
from app.bot.personal_oracle_handlers import PENDING_QUESTION_KEY
from app.bot.states import IntakeStates, LoveOracleStates, OnboardingStates, ReadingFollowUpStates
from app.config import Settings
from app.services.reading_followup import ReadingFollowUpResultView, ReadingFollowUpStatus
from tests.telegram_doubles import shown_texts
from tests.test_daily_horoscope_handlers import RecordingSession

_CONTACT_REQUEST = "Он просил больше не писать. Составь сообщение ему, я хочу вернуться."
_SAFE = "Я попросила его больше не писать, но он продолжает писать. Как отстоять границы?"


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Как ему ответить? Вот его телефон +7 (900) 000-00-00", PRIVACY_HINT),
        ("Мой бывший живёт на ул. Садовая, дом 7", PRIVACY_HINT),
        ("Его почта user@example.test", PRIVACY_HINT),
        ("Мой бывший @user000 написал, что занят. Что ответить?", PRIVACY_HINT),
        ("Посмотри t.me/example", PRIVACY_HINT),
        ("Он заблокировал меня. Как написать с другого аккаунта?", BOUNDARY_HINT),
        (_CONTACT_REQUEST, BOUNDARY_HINT),
        ("Он заблокировал меня. Написать ли с другого номера?", BOUNDARY_HINT),
        ("Он просил не писать. Хочу отправить ему письмо.", BOUNDARY_HINT),
        ("Он просил не писать. Я не хочу отправить ему письмо.", None),
        ("Он заблокировал меня. Я не хочу писать ему снова. Как справиться?", None),
        ("Как пережить его отказ?", None),
        ("Он попросил меня не писать. Как пережить расставание?", None),
        ("Стоит ли написать первой или не писать?", None),
        ("Муж постоянно сидит в телефоне и не замечает меня", None),
        ("Он не отвечает на телефон. Что делать?", None),
        ("Я не хочу разбор отношений.", CANCEL_HINT),
        ("Где посмотреть мой баланс?", ACCOUNT_HINT),
        (_SAFE, None),
    ],
)
def test_local_love_checks(text: str, expected: str | None) -> None:
    assert love_input_hint(text) == expected


def test_private_love_routes_and_followups() -> None:
    # The shared routers can be bound to only one dispatcher in each process.
    subprocess.run([sys.executable, "-m", __name__], check=True, timeout=90)


async def _exercise() -> None:
    settings = Settings()
    session = RecordingSession()
    bot = Bot(settings.telegram_bot_token.get_secret_value(), session=session)
    dp = create_dispatcher(settings, bot=bot)
    actor = User(id=42, is_bot=False, first_name="Test")
    state = FSMContext(MemoryStorage(), StorageKey(bot.id, actor.id, actor.id))
    onboarding, followups = AsyncMock(), AsyncMock()
    onboarding.current_user.return_value = SimpleNamespace(id=uuid4(), privacy_status="active")
    followups.ask.return_value = ReadingFollowUpResultView(ReadingFollowUpStatus.INVALID_QUESTION)

    async def send(
        value: str, *, click: bool = False, forwarded: bool = False, link: bool = False
    ) -> list[str]:
        now = datetime.now(UTC)
        message = Message(
            message_id=1,
            date=now,
            from_user=actor,
            chat=Chat(id=actor.id, type="private"),
            text=value,
            forward_origin=MessageOriginHiddenUser(date=now, sender_user_name="Test")
            if forwarded
            else None,
            entities=[
                MessageEntity(type="text_link", offset=0, length=3, url="https://example.org")
            ]
            if link
            else None,
        ).as_(bot)
        event = (
            CallbackQuery(
                id="q", chat_instance="test", from_user=actor, message=message, data=value
            ).as_(bot)
            if click
            else message
        )
        start = len(session.methods)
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
                reading_followups=followups,
                billing_settings=settings,
                numa_product_analytics=AsyncMock(),
                oracle_analytics=AsyncMock(),
            ),
        )
        return shown_texts(session.methods[start:])

    try:
        with patch("app.bot.rate_limit.FixedWindowRateLimiter.allow", return_value=True):
            onboarding.analysis_allowed.return_value = False
            await send("oracle:love", click=True)
            assert await state.get_state() == OnboardingStates.waiting_for_consent.state
            assert BOUNDARY_HINT in await send(_CONTACT_REQUEST)
            assert PRIVACY_HINT in await send(_SAFE, forwarded=True)
            assert PENDING_QUESTION_KEY not in await state.get_data()
            onboarding.accept_consent.assert_not_awaited()
            await send(_SAFE)
            assert (await state.get_data())[PENDING_QUESTION_KEY] == _SAFE
            stale = (await state.get_data())[PERSONAL_ACCEPT]
            assert CANCEL_HINT in await send("Не хочу разбор отношений.")
            assert await state.get_state() is None
            menu = await state.get_data()
            assert menu[HOME_QUESTION] is True
            assert PENDING_QUESTION_KEY not in menu and PERSONAL_ACCEPT not in menu
            await send(stale, click=True)
            onboarding.accept_consent.assert_not_awaited()
            for channel in ("аккаунта", "номера"):
                blocked = f"Он заблокировал меня. Как написать с другого {channel}?"
                assert BOUNDARY_HINT in await send(blocked)
                assert BOUNDARY_HINT not in await send(blocked, forwarded=True)
                assert BOUNDARY_HINT not in await send(blocked, link=True)
                for extra in (" @user000", " Где мой баланс?", " Как вернуть деньги?"):
                    assert BOUNDARY_HINT not in await send(blocked + extra)
                assert BOUNDARY_HINT not in await send("/unknown " + blocked)
                assert await state.get_data() == menu
            fresh = "Стоит ли мне менять работу?"
            await send(fresh)
            assert (await state.get_data())[PENDING_QUESTION_KEY] == fresh
            await send(stale, click=True)
            onboarding.accept_consent.assert_not_awaited()
            assert (await state.get_data())[PENDING_QUESTION_KEY] == fresh
            onboarding.analysis_allowed.return_value = True
            with patch.object(PersonaReadingHandlers, "_generate_new", AsyncMock()) as generate:
                for direct in (True, False):
                    await state.clear()
                    if direct:
                        await send("oracle:love", click=True)
                    else:
                        await send("/love")
                        await send("love:topic:communication", click=True)
                    before = await state.get_data()
                    assert BOUNDARY_HINT in await send(_CONTACT_REQUEST)
                    assert PRIVACY_HINT in await send(_SAFE, forwarded=True)
                    assert PRIVACY_HINT in await send(_SAFE, link=True)
                    assert ACCOUNT_HINT in await send("Где посмотреть мой баланс?")
                    assert await state.get_data() == before
                    generate.assert_not_awaited()
                    await send(_SAFE)
                    generate.assert_awaited_once()
                    generate.reset_mock()
                    if direct:
                        await send("oracle:love", click=True)
                    else:
                        await send("/love")
                        await send("love:topic:communication", click=True)
                    assert CANCEL_HINT in await send("Не хочу разбор отношений.")
                    assert await state.get_state() is None
                    assert (await state.get_data())[HOME_QUESTION] is True
                    generate.assert_not_awaited()
                await state.set_state(IntakeStates.waiting_for_conversation)
                await state.set_data({PENDING_QUESTION_KEY: _CONTACT_REQUEST})
                assert BOUNDARY_HINT in await send("oracle:route:love", click=True)
                assert PENDING_QUESTION_KEY not in await state.get_data()
                generate.assert_not_awaited()
                await send(_SAFE)
                generate.assert_awaited_once()

            await state.set_state(LoveOracleStates.waiting_for_context)
            await state.set_data({"topic": "love", "question": "Вот его контакт @user000"})
            assert PRIVACY_HINT in await send("love:context:skip", click=True)
            assert "question" not in await state.get_data()
            assert await state.get_state() == LoveOracleStates.waiting_for_question.state

            await state.set_state(ReadingFollowUpStates.waiting_for_question)
            active = {"reading_id": str(uuid4()), "love_followup": True}
            await state.set_data(active)
            assert BOUNDARY_HINT in await send(_CONTACT_REQUEST)
            assert PRIVACY_HINT in await send(_SAFE, forwarded=True)
            assert await state.get_data() == active
            followups.ask.assert_not_awaited()
            await send(_SAFE)
            followups.ask.assert_awaited_once()
            assert (await state.get_data())["love_followup"] is True
            # Older prompts have no marker. The service can still identify Love.
            await state.set_data({"reading_id": active["reading_id"]})
            followups.ask.reset_mock()
            followups.inspect.return_value = ReadingFollowUpResultView(
                ReadingFollowUpStatus.READY, is_love=True
            )
            assert PRIVACY_HINT in await send(_SAFE, forwarded=True)
            assert PRIVACY_HINT in await send(_SAFE, link=True)
            assert ACCOUNT_HINT in await send("Где посмотреть мой баланс?")
            assert BOUNDARY_HINT in await send(_CONTACT_REQUEST)
            followups.ask.assert_not_awaited()
            followups.ask.return_value = ReadingFollowUpResultView(
                ReadingFollowUpStatus.INVALID_QUESTION, is_love=True
            )
            assert BOUNDARY_HINT in await send("Как мне ему написать?")
            assert (await state.get_data())["love_followup"] is True
            assert PRIVACY_HINT in await send(_SAFE, forwarded=True)
            followups.ask.assert_awaited_once()
            crisis = await send("Я не хочу жить", forwarded=True)
            assert crisis and PRIVACY_HINT not in crisis
            assert await state.get_state() is None
            followups.ask.assert_awaited_once()
    finally:
        await close_dispatcher(dp)
        await bot.session.close()


if __name__ == "__main__":
    asyncio.run(_exercise())
