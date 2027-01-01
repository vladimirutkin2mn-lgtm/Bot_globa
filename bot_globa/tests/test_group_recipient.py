"""Group links identify a game, never a group, pair or player."""

import asyncio
import subprocess
import sys
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import pytest
from aiogram import Bot
from aiogram.exceptions import TelegramNetworkError
from aiogram.filters import CommandObject
from aiogram.methods import SendMessage
from aiogram.types import CallbackQuery, Chat, Message, User

from app.bot.consent import DESTINATION
from app.bot.home_question import HOME_QUESTION
from app.bot.main import close_dispatcher, create_dispatcher
from app.bot.numa_runtime_analytics import runtime_signal
from app.bot.states import (
    HoroscopeStates,
    LoveOracleStates,
    OnboardingStates,
    PaymentStates,
    ReadingFollowUpStates,
)
from app.config import Settings
from app.providers.numa_product_analytics import ProductFunnelEvent
from tests.telegram_doubles import shown_texts
from tests.test_daily_horoscope_handlers import RecordingSession, _state

_LINKS = {
    "compatibility:love": "game_compatibility_love",
    "compatibility:astro": "game_compatibility_astro",
    "duel:astro": "game_duel_astro",
}


def test_game_links_through_registered_handlers() -> None:
    # Singleton routers can only be installed once in a process.
    subprocess.run([sys.executable, "-m", __name__], check=True, timeout=90)


async def _exercise() -> None:
    settings = Settings()
    session = RecordingSession()
    bot = Bot(settings.telegram_bot_token.get_secret_value(), session=session)
    dp = create_dispatcher(settings, bot=bot)
    state = _state(bot)
    actor = User(id=42, first_name="A", is_bot=False)
    me = User(id=bot.id, first_name="Numa", username="numa_test", is_bot=True)
    account = uuid4()
    onboarding = AsyncMock()
    onboarding.current_user.return_value = SimpleNamespace(id=account)
    onboarding.analysis_allowed.return_value = False
    profiles = AsyncMock()
    profiles.consent_state.return_value = None
    analytics = AsyncMock()
    group = AsyncMock()

    async def send(value: str, chat_id: int = 42) -> str:
        message = Message(
            message_id=1,
            date=datetime.now(UTC),
            chat=Chat(id=chat_id, type="supergroup" if chat_id < 0 else "private"),
            from_user=actor,
            text=value,
        ).as_(bot)
        is_command = value.startswith("/")
        event = (
            message
            if is_command
            else CallbackQuery(
                id="click", chat_instance="test", from_user=actor, message=message, data=value
            ).as_(bot)
        )
        start = len(session.methods)
        await dp.propagate_event(
            "message" if is_command else "callback_query",
            event,
            **dict(
                dp.workflow_data,
                state=state,
                raw_state=await state.get_state(),
                bot=bot,
                privacy_retention_days=30,
                onboarding=onboarding,
                birth_profile_service=profiles,
                numa_product_analytics=analytics,
                analytics=group,
                oracle_analytics=None,
            ),
        )
        return "\n".join(shown_texts(session.methods[start:]))

    def actions() -> list[str]:
        markup = getattr(session.methods[-1], "reply_markup", None)
        assert markup
        return [button.callback_data for row in markup.inline_keyboard for button in row]

    try:
        with (
            patch("app.bot.rate_limit.FixedWindowRateLimiter.allow", return_value=True),
            patch.object(bot, "get_me", return_value=me),
        ):
            for pair, payload in _LINKS.items():
                await send("p108:private:" + pair, -900)
                keyboard = getattr(session.methods[-1], "reply_markup", None)
                assert keyboard and keyboard.inline_keyboard[0][0].url == (
                    "https://t.me/numa_test?start=" + payload
                )
                target = pair.split(":")[1]
                message = Message(
                    message_id=5,
                    date=datetime.now(UTC),
                    chat=Chat(id=42, type="private"),
                    from_user=actor,
                    text="/start " + payload,
                )
                original = runtime_signal(
                    message, command=CommandObject(command="start", args=target)
                )
                tagged = runtime_signal(
                    message, command=CommandObject(command="start", args=payload)
                )
                assert tagged == original and original is not None
                await send(message.text or "", -900)
                assert not await send(message.text or "", 43)
            analytics.track.assert_not_awaited()
            assert not onboarding.mock_calls
            for form in (
                PaymentStates.waiting_for_receipt_contact,
                ReadingFollowUpStates.waiting_for_question,
                OnboardingStates.waiting_for_consent,
                None,
            ):
                await state.set_state(form)
                draft = {"pending": "private"}
                await state.set_data(draft)
                for payload in (*_LINKS.values(), "game_duel_astro_extra"):
                    assert "завершите" in await send("/start " + payload)
                    assert await state.get_data() == draft
                    assert await state.get_state() == (form.state if form else None)
            analytics.track.assert_not_awaited()
            assert not onboarding.mock_calls
            await state.clear()
            for target in ("astro", "love"):
                await send("/start " + target)
                assert (await state.get_data())[DESTINATION] == target
                await state.clear()
            analytics.track.assert_not_awaited()

            for pair, payload in _LINKS.items():
                game, target = pair.split(":")
                link = "/start@numa_test " + payload
                onboarding.analysis_allowed.return_value = False
                analytics.reset_mock()
                await state.set_state(OnboardingStates.waiting_for_consent)
                await state.set_data({HOME_QUESTION: True})
                failure = TelegramNetworkError(
                    method=SendMessage(chat_id=42, text="test"), message="timeout"
                )
                with (
                    patch("app.bot.consent.show_screen", side_effect=failure),
                    pytest.raises(TelegramNetworkError),
                ):
                    await send(link)
                assert await state.get_data() == {HOME_QUESTION: True}
                assert await state.get_state() == OnboardingStates.waiting_for_consent.state
                analytics.track.assert_not_awaited()

                await send(link)
                assert await state.get_data() == {DESTINATION: target}
                assert "onboarding:consent:" + target in actions()
                analytics.track.assert_awaited_once()
                entry = analytics.track.await_args.kwargs
                assert entry["user_id"] == account
                assert entry["event"] is ProductFunnelEvent.RECIPIENT_ENTRY
                assert entry["properties"] == {"campaign_code": payload + "_v1"}
                assert entry["attribution"].source == "group_" + game
                assert "завершите" in await send(link)
                analytics.track.assert_awaited_once()

                onboarding.analysis_allowed.return_value = True
                await send("onboarding:consent:" + target)
                if target == "love":
                    await send(next(x for x in actions() if x.startswith("love:topic:")))
                    assert await state.get_state() == LoveOracleStates.waiting_for_question.state
                else:
                    assert await state.get_state() == HoroscopeStates.waiting_for_consent.state
                    await send("astro:consent:decline")
                    profiles.grant_consent.assert_not_awaited()
                    assert await state.get_state() is None
                analytics.track.assert_awaited_once()
                await state.clear()
                await send(link)
                assert analytics.track.await_args.kwargs == entry
                await state.clear()
            analytics.track.side_effect = RuntimeError("offline")
            await send("/start game_duel_astro")
            assert await state.get_state() == HoroscopeStates.waiting_for_consent.state
    finally:
        await close_dispatcher(dp)
        await bot.session.close()


if __name__ == "__main__":
    asyncio.run(_exercise())
