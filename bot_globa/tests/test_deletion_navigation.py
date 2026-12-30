"""Exercise the deployed navigation order with a real dispatcher, no external I/O."""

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

from app.bot import core_handlers, texts
from app.bot.main import close_dispatcher, create_dispatcher
from app.bot.persona_handlers import PersonaReadingHandlers
from app.bot.privacy_confirmation import CONFIRM
from app.bot.states import MemoryStates, ReadingFollowUpStates, TarotStates
from app.config import Settings
from app.services.data_deletion import DataDeletionOutcome
from app.services.onboarding import OnboardingStep


def test_confirmation_navigation_with_the_registered_middleware() -> None:
    # Aiogram's production routers have one parent. Run in a fresh interpreter.
    subprocess.run([sys.executable, "-m", "tests.test_deletion_navigation"], check=True, timeout=90)


async def _exercise() -> None:
    settings = Settings()
    bot = Bot(settings.telegram_bot_token.get_secret_value())
    dp = create_dispatcher(settings, bot=bot)
    actor = User(id=731, first_name="Test", is_bot=False)
    user = SimpleNamespace(id=uuid4(), privacy_status="active")
    state = FSMContext(MemoryStorage(), StorageKey(bot.id, actor.id, actor.id))
    onboarding = AsyncMock()
    onboarding.current_user.return_value = user
    deletion = AsyncMock()
    deletion.delete_account.return_value = DataDeletionOutcome.DELETED

    async def click(data: str) -> None:
        event = CallbackQuery(
            id=uuid4().hex,
            from_user=actor,
            chat_instance="private",
            data=data,
            message=Message(
                message_id=1,
                date=datetime.now(UTC),
                chat=Chat(id=actor.id, type="private"),
                from_user=actor,
            ),
        ).as_(bot)
        await dp.propagate_event(
            "callback_query",
            event,
            bot=bot,
            state=state,
            raw_state=await state.get_state(),
            onboarding=onboarding,
            data_deletion=deletion,
            privacy_retention_days=30,
        )

    try:
        with (
            patch.object(bot.session, "make_request", AsyncMock(side_effect=AssertionError("I/O"))),
            patch.object(core_handlers, "show_screen", AsyncMock()),
            patch.object(core_handlers, "send_artifact", AsyncMock()),
            patch.object(CallbackQuery, "answer", AsyncMock()) as answer,
        ):
            await click("privacy:delete_all")
            old = (await state.get_data())["privacy_delete_action_v2"]
            await click("privacy:menu")
            await click(old)
            deletion.delete_account.assert_not_awaited()
            await click("privacy:delete_all")
            fresh = (await state.get_data())["privacy_delete_action_v2"]
            await click(old)
            deletion.delete_account.assert_not_awaited()
            await click(fresh)
            deletion.delete_account.assert_awaited_once_with(user.id)
            assert await state.get_data() == {}

            draft = {"reading_id": str(uuid4()), "include_session_context": True}
            await state.set_state(ReadingFollowUpStates.waiting_for_question)
            await state.set_data(draft)
            for token in (old, fresh, CONFIRM):
                await click(token)
                assert await state.get_data() == draft
                assert await state.get_state() == ReadingFollowUpStates.waiting_for_question.state
            await state.clear()

            # New user with a separate rate-limit window. The sixth callback is throttled.
            actor = actor.model_copy(update={"id": 732})
            state = FSMContext(MemoryStorage(), StorageKey(bot.id, actor.id, actor.id))
            for _ in range(5):
                await click("privacy:delete_all")
            assert (await state.get_data()).get("privacy_delete_action_v2")
            answer.reset_mock()
            await click("privacy:cancel")
            answer.assert_awaited_once_with(texts.RATE_LIMITED, show_alert=True)
            assert "privacy_delete_action_v2" not in await state.get_data()
            deletion.delete_account.assert_awaited_once()

            actor = actor.model_copy(update={"id": 733})
            state = FSMContext(MemoryStorage(), StorageKey(bot.id, actor.id, actor.id))
            onboarding.analysis_allowed.return_value = True
            for text in ("Да, удалить безвозвратно", "Я не хочу жить"):
                await state.set_state(TarotStates.waiting_for_question)
                await state.set_data({"topic": "decision"})
                await click("menu:privacy")
                await click("privacy:delete_all")
                assert (await state.get_data()).get("privacy_delete_action_v2")
                message = Message(
                    message_id=3,
                    date=datetime.now(UTC),
                    chat=Chat(id=actor.id, type="private"),
                    from_user=actor,
                    text=text,
                ).as_(bot)
                with (
                    patch.object(PersonaReadingHandlers, "_generate_new", AsyncMock()) as generate,
                    patch.object(core_handlers, "show_home", AsyncMock()) as home,
                    patch.object(Message, "answer", AsyncMock()) as help_reply,
                ):
                    await dp.propagate_event(
                        "message",
                        message,
                        bot=bot,
                        state=state,
                        raw_state=await state.get_state(),
                        onboarding=onboarding,
                        data_deletion=deletion,
                        privacy_retention_days=30,
                    )
                    generate.assert_not_awaited()
                    deletion.delete_account.assert_awaited_once()
                    assert await state.get_data() == {}
                    if text.startswith("Да"):
                        home.assert_awaited_once()
                        help_reply.assert_not_awaited()
                    else:
                        home.assert_not_awaited()
                        help_reply.assert_awaited_once()
            # Neither a command nor the next text after leaving deletion should
            # silently rewrite the memory item that was previously being edited.
            for user_id, exit_method in enumerate(("restart", "back", "expire"), start=734):
                actor = actor.model_copy(update={"id": user_id})
                state = FSMContext(MemoryStorage(), StorageKey(bot.id, actor.id, actor.id))
                await state.set_state(MemoryStates.waiting_for_correction)
                await state.set_data({"memory_item_id": str(uuid4())})
                await click("menu:privacy")
                await click("privacy:delete_all")
                data = await state.get_data()
                assert set(data) == {
                    "privacy_delete_action_v2",
                    "privacy_delete_owner",
                    "privacy_delete_until",
                }
                memory = AsyncMock()
                if exit_method == "restart":
                    onboarding.start.return_value = (user, OnboardingStep.COMPLETE)
                    command = Message(
                        message_id=5,
                        date=datetime.now(UTC),
                        chat=Chat(id=actor.id, type="private"),
                        from_user=actor,
                        text="/start",
                    ).as_(bot)
                    with patch.object(core_handlers, "show_home", AsyncMock()):
                        await dp.propagate_event(
                            "message",
                            command,
                            bot=bot,
                            state=state,
                            raw_state=await state.get_state(),
                            onboarding=onboarding,
                            oracle_memory=memory,
                            privacy_retention_days=30,
                        )
                    onboarding.start.assert_awaited_once()
                    memory.correct_item.assert_not_awaited()
                elif exit_method == "back":
                    await click("privacy:cancel")
                else:
                    await state.update_data(privacy_delete_until=0)
                    await click(data["privacy_delete_action_v2"])
                assert await state.get_state() is None
                assert await state.get_data() == {}
                await click(data["privacy_delete_action_v2"])
                deletion.delete_account.assert_awaited_once()
    finally:
        await close_dispatcher(dp)
        await bot.session.close()


if __name__ == "__main__":
    asyncio.run(_exercise())
