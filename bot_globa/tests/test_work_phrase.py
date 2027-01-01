"""Real dispatcher, with synthetic Telegram and no network, model or payment calls."""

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
from aiogram.methods import SendMessage
from aiogram.types import CallbackQuery, Chat, InaccessibleMessage, Message, User

from app.bot import texts
from app.bot.home_question import HOME_QUESTION
from app.bot.main import close_dispatcher, create_dispatcher
from app.bot.personal_oracle_handlers import AUTO_PROMPT, PENDING_QUESTION_KEY
from app.bot.states import (
    DIRECT_MODE_KEY,
    IntakeStates,
    OnboardingStates,
    PaymentStates,
    ReadingFollowUpStates,
    TarotStates,
)
from app.config import Settings
from app.services.onboarding import OnboardingStep
from tests.telegram_doubles import shown_texts
from tests.test_daily_horoscope_handlers import RecordingSession, _state


def test_only_a_free_private_chat_opens_the_work_exercise() -> None:
    # Router installation attaches the singletons to one parent.
    subprocess.run([sys.executable, "-m", __name__], check=True, timeout=90)


async def _exercise() -> None:
    settings = Settings()
    session = RecordingSession()
    bot = Bot(settings.telegram_bot_token.get_secret_value(), session=session)
    dp = create_dispatcher(settings, bot=bot)
    actor = User(id=42, first_name="Reader", is_bot=False)
    state = _state(bot)
    onboarding = AsyncMock()
    onboarding.current_user.return_value = None
    onboarding.start.return_value = actor, OnboardingStep.CONSENT
    onboarding.analysis_allowed.return_value = False
    analytics = AsyncMock()
    anonymous = AsyncMock()
    enter = "/start work_phrase"

    async def send(
        value: str, chat_id: int = 42, *, group: bool = False, missing: bool = False
    ) -> str:
        message = Message(
            message_id=1,
            date=datetime.now(UTC),
            from_user=actor,
            chat=Chat(id=chat_id, type="supergroup" if group else "private"),
            text=value,
        ).as_(bot)
        click = value.startswith("work_phrase:")
        action = (
            CallbackQuery(
                id="button",
                chat_instance="test",
                data=value,
                from_user=actor,
                message=InaccessibleMessage(chat=message.chat, message_id=1)
                if missing
                else message,
            ).as_(bot)
            if click
            else message
        )
        index = len(session.methods)
        await dp.propagate_event(
            "callback_query" if click else "message",
            action,
            **dict(
                dp.workflow_data,
                bot=bot,
                state=state,
                raw_state=await state.get_state(),
                privacy_retention_days=30,
                onboarding=onboarding,
                numa_product_analytics=analytics,
                analytics=anonymous,
            ),
        )
        return "\n".join(shown_texts(session.methods[index:]))

    def buttons() -> dict[str, str]:
        markup = getattr(session.methods[-1], "reply_markup", None)
        assert markup
        return {item.text: item.callback_data for row in markup.inline_keyboard for item in row}

    try:
        with (
            patch("app.bot.rate_limit.FixedWindowRateLimiter.allow", return_value=True),
            patch.object(
                bot,
                "me",
                return_value=User(id=bot.id, first_name="Bot", is_bot=True, username="numa_test"),
            ),
        ):
            prompt = "Мне легче работать, когда…"
            assert prompt not in await send(enter, -100, group=True)
            assert not await send("work_phrase:day", -100, group=True)
            assert not await send(enter, 43)
            assert not await send("work_phrase:day", 43)
            assert prompt in await send(enter)
            choices = buttons()
            assert "Мне легче работать, когда мы ненадолго сверяемся в середине дня." in await send(
                choices["Свериться днём"]
            )
            result = buttons()
            assert prompt in await send(result["← Другой вариант"])
            evening = await send(choices["Показать вечером"])
            assert "я показываю готовую часть вечером" in evening
            assert (
                "Вы сами решаете, говорить ли это коллеге. Если хотите обсудить ситуацию с Numa, "
                "нажмите „Задать свой вопрос“."
            ) in evening
            assert "Numa не отправит ваш ответ в группу" in await send(choices["Показать вечером"])
            assert await state.get_state() is None and not await state.get_data()
            assert not onboarding.mock_calls
            analytics.track.assert_not_awaited()
            anonymous.track.assert_awaited_once_with(
                None, "group_work_phrase_opened", {"source": "group_add"}
            )
            assert texts.MAIN_MENU in await send(result["← В главное меню"])
            assert (await state.get_data())[HOME_QUESTION]
            onboarding.start.assert_awaited_once()
            recipient = uuid4()
            onboarding.current_user.return_value = SimpleNamespace(id=recipient)
            await state.set_state(OnboardingStates.waiting_for_consent)
            assert prompt in await send("/start@numa_test work_phrase")
            assert await state.get_state() is None
            for allowed in (True, False):
                onboarding.analysis_allowed.return_value = allowed
                failure = TelegramNetworkError(
                    method=SendMessage(chat_id=42, text="test"), message="timeout"
                )
                with (
                    patch("app.bot.personal_oracle_handlers.show_screen", side_effect=failure),
                    pytest.raises(TelegramNetworkError),
                ):
                    await send(result["Задать свой вопрос"])
                assert await state.get_state() is None and not await state.get_data()
                assert prompt in await send(enter)
            analytics.track.assert_not_awaited()
            await send(result["Задать свой вопрос"])
            analytics.track.assert_awaited_once()
            entry = analytics.track.await_args.kwargs
            assert entry["event"] == "numa_recipient_entry"
            assert entry["user_id"] == recipient
            assert entry["attribution"].source == "group_compatibility"
            assert entry["properties"] == {"campaign_code": "work_phrase_ask_v1"}
            assert await state.get_state() == OnboardingStates.waiting_for_consent.state
            assert (await state.get_data())[DIRECT_MODE_KEY] == "auto"
            for pending in (
                TarotStates.waiting_for_question,
                PaymentStates.waiting_for_receipt_contact,
                ReadingFollowUpStates.waiting_for_question,
                OnboardingStates.waiting_for_consent,
            ):
                draft = {PENDING_QUESTION_KEY: "мой вопрос"}
                await state.set_state(pending)
                await state.set_data(draft)
                for action in (
                    enter,
                    "/start@numa_test work_phrase",
                    *choices.values(),
                    *result.values(),
                ):
                    assert prompt not in await send(action)
                    assert await state.get_state() == pending.state
                    assert await state.get_data() == draft
                assert not await send("work_phrase:ask", missing=True)
                assert await state.get_state() == pending.state
                assert await state.get_data() == draft
            await state.clear()
            payment = {"payment_resume_screen": {"token": "synthetic"}}
            await state.set_data(payment)
            assert prompt not in await send(enter)
            await send(result["Задать свой вопрос"])
            assert await state.get_data() == payment
            onboarding.accept_consent.assert_not_awaited()
            analytics.track.assert_awaited_once()
            await state.clear()
            onboarding.analysis_allowed.return_value = True
            assert prompt in await send(enter)
            analytics.track.side_effect = RuntimeError("unavailable")
            assert AUTO_PROMPT in await send(choices["Задать свой вопрос"])
            assert analytics.track.await_count == 2
            assert analytics.track.await_args.kwargs == entry
            assert await state.get_state() == IntakeStates.waiting_for_conversation.state
            assert await state.get_data() == {DIRECT_MODE_KEY: "auto"}
    finally:
        await close_dispatcher(dp)
        await bot.session.close()


if __name__ == "__main__":
    asyncio.run(_exercise())
