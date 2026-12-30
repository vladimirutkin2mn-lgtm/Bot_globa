"""Actual aiogram privacy callbacks with MemoryStorage and a recording session."""

import re
from collections.abc import AsyncGenerator, Callable, Sequence
from datetime import UTC, datetime
from time import time
from typing import Any, cast
from uuid import UUID

import pytest
from aiogram.methods import AnswerCallbackQuery
from aiogram.types import Chat, InlineKeyboardMarkup, Message, Update
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.bot import texts
from app.db.models import Analysis, CreditTransaction, User
from app.providers.analytics import NoOpAnalyticsClient
from app.repositories.analyses import SqlAlchemyAnalysisRepository
from app.repositories.private_content import AnalysisSource, EncryptedAnalysisContentRepository
from app.repositories.users import SqlAlchemyUserRepository
from app.services.data_deletion import DataDeletionOutcome, DataDeletionService
from app.services.onboarding import OnboardingService, TelegramIdentity
from app.services.sensitive_content import AESGCMSensitiveContentCipher
from tests.telegram_doubles import shown_texts
from tests.test_telegram_handlers import (
    Harness,
    callback_update,
    start_update,
)
from tests.test_telegram_handlers import (
    harness as _harness_fixture,
)


@pytest.fixture
async def privacy_harness() -> AsyncGenerator[Harness, None]:
    fixture_function = cast(
        "Callable[[], AsyncGenerator[Harness, None]]",
        _harness_fixture._fixture_function,
    )
    generator = fixture_function()
    async for value in generator:
        yield value


class RecordingDeletion:
    def __init__(self) -> None:
        self.calls: list[UUID] = []

    async def delete_account(self, user_id: UUID) -> DataDeletionOutcome:
        self.calls.append(user_id)
        return (
            DataDeletionOutcome.DELETED
            if len(self.calls) == 1
            else DataDeletionOutcome.ALREADY_DELETED
        )


def _rendered(methods: Sequence[Any]) -> list[str]:
    return shown_texts(methods)


def _confirmation(methods: Sequence[Any]) -> str:
    prompt = next(
        method for method in reversed(methods) if texts.DELETE_ALL_PROMPT in shown_texts([method])
    )
    keyboard = prompt.reply_markup
    assert isinstance(keyboard, InlineKeyboardMarkup)
    confirm, cancel = [button for row in keyboard.inline_keyboard for button in row]
    assert cancel.callback_data == "privacy:cancel"
    assert confirm.callback_data is not None
    return confirm.callback_data


class DeletionChat:
    def __init__(self, harness: Harness) -> None:
        self.dispatcher, self.bot, self.telegram, self.users, self.onboarding = harness
        self.deletion = RecordingDeletion()
        self.state = self.dispatcher.fsm.get_context(bot=self.bot, chat_id=42, user_id=42)

    async def send(self, update: Update) -> None:
        before = len(self.telegram.methods)
        await self.dispatcher.feed_update(
            self.bot,
            update,
            onboarding=self.onboarding,
            privacy_retention_days=30,
            data_deletion=self.deletion,
        )
        if update.callback_query:
            assert any(
                isinstance(method, AnswerCallbackQuery)
                and method.callback_query_id == update.callback_query.id
                for method in self.telegram.methods[before:]
            )

    async def prompt(self, update_id: int) -> str:
        before = len(self.telegram.methods)
        await self.send(callback_update("privacy:delete_all", update_id))
        return _confirmation(self.telegram.methods[before:])


@pytest.fixture
async def chat(privacy_harness: Harness) -> DeletionChat:
    chat = DeletionChat(privacy_harness)
    await chat.send(start_update())
    # The in-memory repository does not apply the database's column defaults.
    chat.users.users[42].privacy_status = "active"
    await chat.send(callback_update("menu:privacy", 2))
    return chat


async def test_actual_privacy_screen_prompt_and_cancel(chat: DeletionChat) -> None:
    action = await chat.prompt(3)
    await chat.send(callback_update("privacy:cancel", 4))
    await chat.send(callback_update(action, 5))
    rendered = _rendered(chat.telegram.methods)
    assert any("30" in value and "шифруются" in value and "памяти" in value for value in rendered)
    assert texts.DELETE_ALL_PROMPT in rendered
    for notice in (texts.PRIVACY_INFO, texts.DELETE_ALL_PROMPT):
        assert "Telegram ID" in notice and "24 часов" in notice and "зашифрованном" in notice
    assert "попробуем" in texts.DELETE_ALL_PROMPT
    assert "не подтверждает отмену" in texts.DELETE_ALL_DONE
    assert texts.DELETE_ALL_CANCELLED in rendered
    assert not chat.deletion.calls and texts.DELETE_ALL_DONE not in rendered


async def test_actual_confirmation_is_single_use_and_clears_fsm(chat: DeletionChat) -> None:
    action = await chat.prompt(3)
    assert re.fullmatch(r"privacy:confirm_all:[0-9a-f]{32}", action)
    assert len(action.encode()) <= 64
    owner = chat.users.users[42].id
    data = await chat.state.get_data()
    assert data["privacy_delete_action_v2"] == action
    assert data["privacy_delete_owner"] == str(owner)
    assert isinstance(data["privacy_delete_until"], int) and data["privacy_delete_until"] > time()
    assert not chat.deletion.calls
    await chat.send(callback_update(action, 4))
    assert await chat.state.get_state() is None
    assert await chat.state.get_data() == {}
    await chat.send(callback_update(action, 5))
    assert chat.deletion.calls == [owner]
    assert _rendered(chat.telegram.methods).count(texts.DELETE_ALL_DONE) == 1


@pytest.mark.parametrize("reason", ["restart", "owner_changed", "expired", "old_notice"])
async def test_confirmation_does_not_survive_restart_account_change_or_timeout(
    chat: DeletionChat, reason: str
) -> None:
    action = await chat.prompt(3)
    if reason == "restart":
        await chat.send(start_update(4))
    elif reason == "old_notice":
        data = await chat.state.get_data()
        data["privacy_delete_action"] = data.pop("privacy_delete_action_v2")
        await chat.state.set_data(data)
    elif reason == "owner_changed":
        # Keep the same Telegram ID and a live FSM to isolate the account binding.
        old = chat.users.users.pop(42)
        new, _ = await chat.onboarding.start(TelegramIdentity(42, None, "Test", "ru"))
        new.privacy_status = "active"
        assert new.id != old.id
    else:
        await chat.state.update_data(privacy_delete_until=int(time()) - 1)
    await chat.send(callback_update(action, 5))
    assert not chat.deletion.calls
    assert texts.DELETE_ALL_DONE not in _rendered(chat.telegram.methods)


@pytest.mark.parametrize("legacy", [False, True])
async def test_stale_or_legacy_confirmation_preserves_the_new_choice(
    chat: DeletionChat, legacy: bool
) -> None:
    first = await chat.prompt(3)
    current = await chat.prompt(4)
    before = await chat.state.get_data()
    await chat.send(callback_update("privacy:confirm_all" if legacy else first, 5))
    assert not chat.deletion.calls
    assert texts.DELETE_ALL_DONE not in _rendered(chat.telegram.methods)
    assert await chat.state.get_data() == before
    assert first != current
    await chat.send(callback_update(current, 6))
    assert chat.deletion.calls == [chat.users.users[42].id]


@pytest.mark.parametrize(
    ("sender", "chat_id", "kind"), [(43, 42, "private"), (42, 43, "private"), (42, -100, "group")]
)
async def test_only_own_private_chat_can_confirm(
    chat: DeletionChat, sender: int, chat_id: int, kind: str
) -> None:
    action = await chat.prompt(3)
    before = await chat.state.get_data()
    if sender != 42:
        other, _ = await chat.onboarding.start(TelegramIdentity(sender, None, "Test", "ru"))
        other.privacy_status = "active"
    update = callback_update(action, 4, user_id=sender)
    callback = update.callback_query
    assert callback and isinstance(callback.message, Message)
    message = callback.message.model_copy(update={"chat": Chat(id=chat_id, type=kind)})
    callback = callback.model_copy(update={"message": message})
    # Even a copied valid prompt must fail the private-chat check.
    foreign = chat.dispatcher.fsm.get_context(bot=chat.bot, chat_id=chat_id, user_id=sender)
    try:
        await foreign.set_state(await chat.state.get_state())
        await foreign.set_data(before)
        await chat.send(update.model_copy(update={"callback_query": callback}))
    finally:
        await foreign.clear()
    assert not chat.deletion.calls
    assert texts.DELETE_ALL_DONE not in _rendered(chat.telegram.methods)
    assert await chat.state.get_data() == before
    await chat.send(callback_update(action, 5))
    assert chat.deletion.calls == [chat.users.users[42].id]


@pytest.mark.postgres
async def test_postgres_privacy_handler_tombstones_and_isolates_recreated_account(
    privacy_harness: Harness,
    payment_db: async_sessionmaker[AsyncSession],
) -> None:
    dispatcher, bot, telegram, _, _ = privacy_harness
    sentinel = "PRIVATE-FSM-HANDLER-SENTINEL-9c83"
    cipher = AESGCMSensitiveContentCipher("privacy-handler-postgres-test-key-material")
    async with payment_db() as session:
        users = SqlAlchemyUserRepository(session)
        onboarding = OnboardingService(users, NoOpAnalyticsClient())
        user, _ = await onboarding.start(TelegramIdentity(42, "anna", "Анна", "ru"))
        await onboarding.accept_consent(42)
        analyses = SqlAlchemyAnalysisRepository(session, cipher, 30)
        draft, _ = await analyses.create_or_resume(user.id)
        draft.intake_step = "waiting_for_goal"
        await analyses.store_private_source(
            draft,
            AnalysisSource(
                messages=[{"text": sentinel}],
                participants={"A": sentinel},
                user_goal=sentinel,
            ),
        )
        completed = Analysis(
            user_id=user.id,
            status="completed",
            intake_step="complete",
            completed_at=datetime.now(UTC),
            report_access="full",
        )
        session.add(completed)
        await session.flush()
        private_content = EncryptedAnalysisContentRepository(session, cipher, 30)
        assert await private_content.store_result(completed.id, {"summary": sentinel})
        await session.commit()
        original_user_id = user.id
        draft_id, completed_id = draft.id, completed.id

        context = dispatcher.fsm.get_context(bot=bot, chat_id=42, user_id=42)
        await context.set_state("private_state")
        await context.set_data({"private": sentinel})
        common = {
            "onboarding": onboarding,
            "privacy_retention_days": 30,
            "data_deletion": DataDeletionService(session, NoOpAnalyticsClient()),
        }
        await dispatcher.feed_update(bot, callback_update("menu:privacy", 20), **common)
        await dispatcher.feed_update(bot, callback_update("privacy:delete_all", 21), **common)
        action = _confirmation(telegram.methods)
        await dispatcher.feed_update(bot, callback_update(action, 22), **common)
        assert await context.get_state() is None
        assert await context.get_data() == {}

        tombstone = await session.get(User, original_user_id)
        assert tombstone is not None and tombstone.privacy_status == "deleted"
        assert tombstone.telegram_user_id is None
        assert await analyses.load_private_source(draft) is None
        deleted_analysis = await analyses.get_owned(completed_id, original_user_id)
        assert deleted_analysis is not None and deleted_analysis.status == "deleted"
        assert await analyses.load_private_result(completed_id, original_user_id) is None

        await dispatcher.feed_update(bot, callback_update(action, 23), **common)
        await dispatcher.feed_update(bot, start_update(24), **common)
        recreated = await onboarding.current_user(42)
        assert recreated is not None and recreated.id != original_user_id
        new_state, new_data = await context.get_state(), await context.get_data()
        await dispatcher.feed_update(bot, callback_update(action, 25), **common)
        await session.refresh(recreated)
        assert recreated.telegram_user_id == 42
        assert recreated.privacy_status == "active"
        assert await context.get_state() == new_state
        assert await context.get_data() == new_data
        assert await analyses.get_owned(draft_id, recreated.id) is None
        assert await analyses.get_owned(completed_id, recreated.id) is None
        assert (
            await session.scalar(
                select(func.count())
                .select_from(CreditTransaction)
                .where(CreditTransaction.user_id == recreated.id)
            )
            == 0
        )
        rendered = _rendered(telegram.methods)
        assert rendered.count(texts.DELETE_ALL_DONE) == 1
        assert all(sentinel not in value for value in rendered)
