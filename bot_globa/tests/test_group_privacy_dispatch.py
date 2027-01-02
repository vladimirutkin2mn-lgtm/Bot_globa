"""Route synthetic Telegram events through the assembled bot, without Telegram or DB I/O."""

import asyncio
import subprocess
import sys
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from uuid import uuid4

from aiogram import Bot
from aiogram.dispatcher.event.bases import UNHANDLED
from aiogram.fsm.context import FSMContext
from aiogram.fsm.storage.base import StorageKey
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import CallbackQuery, Chat, Message, SuccessfulPayment, User

from app.bot import memory_handlers, refund_handlers, telegram_stars_handlers
from app.bot.main import close_dispatcher, create_dispatcher
from app.bot.numa_runtime_analytics import runtime_signal
from app.bot.states import OnboardingStates
from app.config import Settings
from app.services.telegram_stars_service import (
    TelegramStarsCompletion,
    TelegramStarsStateError,
    stars_payload,
)


def test_public_chats_cannot_enter_private_routes() -> None:
    # Aiogram routers accept exactly one parent, including the singletons in other tests.
    subprocess.run(
        [sys.executable, "-m", "tests.test_group_privacy_dispatch"], check=True, timeout=90
    )


async def _exercise_dispatcher() -> None:
    settings = Settings()
    dp = create_dispatcher(settings)
    bot = Bot(settings.telegram_bot_token.get_secret_value())
    me = User(id=bot.id, is_bot=True, first_name="Test", username="scope_test_bot")
    actor = User(id=42, is_bot=False, first_name="Test")
    lookup = AsyncMock(return_value=SimpleNamespace(id=42))
    stars = AsyncMock()
    screen = AsyncMock()
    answer = AsyncMock()
    callback_answer = AsyncMock()

    def message(kind: str, text: str | None = None) -> Message:
        return Message(
            message_id=1,
            date=datetime.now(UTC),
            from_user=actor,
            text=text,
            chat=Chat(id=actor.id if kind == "private" else -100, type=kind),
        ).as_(bot)

    async def send(event: Message | CallbackQuery, raw_state: str | None = None) -> object:
        state = FSMContext(MemoryStorage(), StorageKey(bot.id, -100, actor.id))
        if raw_state:
            await state.set_state(raw_state)
        return await dp.propagate_event(
            "message" if isinstance(event, Message) else "callback_query",
            event,
            bot=bot,
            state=state,
            raw_state=raw_state,
            onboarding=SimpleNamespace(
                current_user=lookup, analysis_allowed=AsyncMock(return_value=True)
            ),
            refunds=SimpleNamespace(
                eligible_purchases=AsyncMock(return_value=[]), history=AsyncMock(return_value=[])
            ),
            oracle_memory=SimpleNamespace(consent_state=AsyncMock(return_value=None)),
            privacy_retention_days=30,
            telegram_stars=SimpleNamespace(complete_successful=stars),
            credits=object(),
        )

    try:
        with (
            patch.object(bot, "get_me", AsyncMock(return_value=me)),
            patch("app.bot.rate_limit.FixedWindowRateLimiter.allow", return_value=True),
            patch.object(bot.session, "make_request", AsyncMock(side_effect=AssertionError("I/O"))),
            patch.object(Message, "answer", answer),
            patch.object(CallbackQuery, "answer", callback_answer),
            patch.object(refund_handlers, "show_screen", screen),
            patch.object(memory_handlers, "show_screen", screen),
            patch.object(telegram_stars_handlers, "show_screen", screen),
        ):
            commands = ("/refund", "/refund_status", "/memory")
            for kind in ("group", "supergroup"):
                for command in commands:
                    for suffix in ("", "@scope_test_bot arg"):
                        answer.reset_mock()
                        await send(message(kind, command + suffix))
                        lookup.assert_not_awaited()
                        screen.assert_not_awaited()
                        answer.assert_awaited_once()
                        assert answer.await_args is not None
                        button = answer.await_args.kwargs["reply_markup"].inline_keyboard[0][0]
                        assert button.url == "https://t.me/scope_test_bot"
                assert await send(message(kind, "/memory@another_bot")) is UNHANDLED
                # A stale FSM can match arbitrary group text without a command or prefix.
                assert (
                    await send(
                        message(kind, "обычный текст"), OnboardingStates.waiting_for_consent.state
                    )
                    is UNHANDLED
                )
                for data in (
                    "privacy:confirm_all",
                    "privacy:confirm_all:" + "a" * 32,
                    "memory:home",
                    "oracle:love",
                    "rfs:preview:test",
                ):
                    cb = CallbackQuery(
                        id="old",
                        from_user=actor,
                        chat_instance="test",
                        data=data,
                        message=message(kind),
                    ).as_(bot)
                    callback_answer.reset_mock()
                    await send(cb)
                    callback_answer.assert_awaited_once()
                    assert runtime_signal(cb) is None
                # A missing command or callback in the redirect list must never fail open.
                with patch(
                    "app.bot.chat_scope_handlers.is_personal_callback_data", return_value=False
                ):
                    assert (
                        await send(
                            CallbackQuery(
                                id="old",
                                from_user=actor,
                                chat_instance="test",
                                message=message(kind),
                                data="menu:daily",
                            ).as_(bot)
                        )
                        is UNHANDLED
                    )
                lookup.assert_not_awaited()
                screen.assert_not_awaited()
                added = message(kind).model_copy(update={"new_chat_members": [me]})
                back = CallbackQuery(
                    id="back",
                    from_user=actor,
                    chat_instance="test",
                    message=message(kind).model_copy(update={"from_user": me}),
                    data="group:party:menu",
                ).as_(bot)
                for entry in (added, message(kind, "/start"), message(kind, "/party"), back):
                    answer.reset_mock()
                    await send(entry)
                    answer.assert_awaited_once()
                    assert answer.await_args is not None
                    assert "играем" in answer.await_args.args[0]
                    assert "/grouphelp" in answer.await_args.args[0]
                    assert "Прошл" not in answer.await_args.args[0]
                    assert "Колод" not in answer.await_args.args[0]
                    menu = answer.await_args.kwargs["reply_markup"]
                    assert [row[0].callback_data for row in menu.inline_keyboard] == [
                        "gcu:open",
                        "v:o:d",
                    ]
                answer.reset_mock()
                await send(message(kind, "/grouphelp"))
                answer.assert_awaited_once()
                assert answer.await_args is not None
                assert "/pastlife" not in answer.await_args.args[0]
                assert "/deck" not in answer.await_args.args[0]
                assert "/compatibility" in answer.await_args.args[0]
                assert "/duel" in answer.await_args.args[0]
                assert runtime_signal(message(kind)) is None

            assert (
                await send(
                    CallbackQuery(
                        id="inline",
                        from_user=actor,
                        chat_instance="test",
                        inline_message_id="test",
                        data="memory:home",
                    ).as_(bot)
                )
                is UNHANDLED
            )
            assert await send(message("channel", "/memory")) is UNHANDLED
            lookup.assert_not_awaited()
            for command in commands:
                lookup.reset_mock()
                await send(message("private", command))
                lookup.assert_awaited_once_with(actor.id)
            assert screen.await_count == 3

            # Settle a service update without revealing the buyer or their balance to a group.
            order_id = uuid4()
            receipt = SuccessfulPayment(
                currency="XTR",
                total_amount=1,
                invoice_payload=stars_payload(order_id),
                telegram_payment_charge_id="synthetic",
                provider_payment_charge_id="test",
            )
            for kind, owner in (("supergroup", False), ("private", True), ("private", False)):
                destination = message(kind)
                if kind == "private" and not owner:
                    destination = destination.model_copy(
                        update={"chat": Chat(id=actor.id + 1, type=kind)}
                    )
                stars.side_effect = [
                    TelegramStarsCompletion("completed", order_id, 1, False),
                    TelegramStarsCompletion("manual_review", order_id, 0, False),
                    TelegramStarsStateError(),
                ]
                for attempt in range(3):
                    screen.reset_mock()
                    stars.reset_mock()
                    await send(destination.model_copy(update={"successful_payment": receipt}))
                    stars.assert_awaited_once()
                    assert screen.await_count == int(owner)
                    if owner and attempt == 0:
                        # Without an order-bound reading the owner must explicitly choose.
                        rows = screen.await_args_list[-1].kwargs["reply_markup"].inline_keyboard
                        actions = [b.callback_data for row in rows for b in row]
                        assert actions == ["menu:readings", "menu:home"]
    finally:
        await close_dispatcher(dp)
        await bot.session.close()


if __name__ == "__main__":
    asyncio.run(_exercise_dispatcher())
