"""Read, replace and sweep private drafts against PostgreSQL without a Telegram connection."""

import asyncio
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import pytest
from aiogram.fsm.context import FSMContext
from aiogram.fsm.storage.base import StorageKey
from aiogram.types import CallbackQuery, Chat, Message, User
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.bot.followup_navigation import FollowUpNavigationMiddleware
from app.bot.horoscope_question import DRAFT_QUESTION_KEY, ROUTED_QUESTION
from app.bot.postgres_fsm import InvalidFSMDataError, PostgresFSMStorage
from app.bot.states import HoroscopeStates, OnboardingStates
from app.config import Settings
from app.db.fsm_models import TelegramFSMState
from app.deployment import DeploymentSettings
from app.services.retention import RetentionResult, cleanup_expired_source
from app.services.sensitive_content import (
    AESGCMSensitiveContentCipher,
    ContentPurpose,
    SensitiveContentError,
    decode_configured_key,
)
from app.workers.maintenance import run_once

pytestmark = pytest.mark.postgres
type Sessions = async_sessionmaker[AsyncSession]
K = StorageKey(bot_id=1, chat_id=21, user_id=21)
CONSENT = OnboardingStates.waiting_for_consent
Q = "Как решиться на переезд?"
DRAFT = {DRAFT_QUESTION_KEY: Q, "personal_oracle_mode": "auto", "personal_consent_action": "nonce"}


def cipher() -> AESGCMSensitiveContentCipher:
    return AESGCMSensitiveContentCipher(
        decode_configured_key(Settings().content_encryption_key.get_secret_value())
    )


async def pending(db: Sessions, key: StorageKey = K) -> PostgresFSMStorage:
    store = PostgresFSMStorage(db, cipher(), retention_days=3)
    await store.set_state(key, CONSENT)
    await store.update_data(key, DRAFT)
    return store


async def fetch(db: Sessions, key: StorageKey = K) -> TelegramFSMState:
    async with db() as session:
        row = await session.scalar(
            select(TelegramFSMState).where(
                TelegramFSMState.user_id == key.user_id, TelegramFSMState.destiny == key.destiny
            )
        )
        assert row is not None
        return row


async def test_deadline_tracks_question_and_survives_details_and_restart(
    payment_db: Sessions,
) -> None:
    start = datetime.now(UTC)
    store = await pending(payment_db)
    first = await fetch(payment_db)
    assert first.data_ciphertext and Q.encode() not in first.data_ciphertext
    due = first.draft_expires_at
    assert due and start + timedelta(days=3) <= due <= datetime.now(UTC) + timedelta(days=3)
    await store.update_data(K, {"oracle_consent_details": True})
    await store.set_data(K, {**DRAFT, "personal_consent_action": "other"})
    assert (await fetch(payment_db)).draft_expires_at == due
    assert await PostgresFSMStorage(payment_db, cipher()).get_data(K) == {
        **DRAFT,
        "personal_consent_action": "other",
    }
    async with payment_db() as session:
        assert await cleanup_expired_source(
            session, now=due - timedelta(microseconds=1)
        ) == RetentionResult(0, 0)
        assert await cleanup_expired_source(session, now=due, dry_run=True) == RetentionResult(1, 0)
        assert (await fetch(payment_db)).draft_expires_at == due
        assert await cleanup_expired_source(session, now=due) == RetentionResult(1, 1)
        assert await cleanup_expired_source(session, now=due) == RetentionResult(0, 0)
    assert await store.get_data(K) == {} and await store.get_state(K) is None


@pytest.mark.parametrize("legacy", [True, False])
async def test_deadline_is_enforced_before_maintenance_and_on_merge(
    payment_db: Sessions, legacy: bool
) -> None:
    store = await pending(payment_db)
    await store.update_data(K, {"unrelated": 43})
    now = datetime.now(UTC)
    async with payment_db.begin() as session:
        await session.execute(
            update(TelegramFSMState).values(
                created_at=now - timedelta(days=32),
                updated_at=now,
                draft_checked_at=None if legacy else now,
                draft_expires_at=None if legacy else now,
            )
        )
    assert await store.get_state(K) is None
    assert await store.get_data(K) == {"unrelated": 43}
    assert await store.update_data(K, {"new": 1}) == {"unrelated": 43, "new": 1}
    assert (await fetch(payment_db)).draft_expires_at is None
    await store.update_data(K, {DRAFT_QUESTION_KEY: "Стоит ли менять работу?"})
    due = (await fetch(payment_db)).draft_expires_at
    assert due and due >= now + timedelta(days=3)


async def test_old_writer_on_upgraded_table_and_unrelated_storage(payment_db: Sessions) -> None:
    store = await pending(payment_db)
    screen = StorageKey(bot_id=1, chat_id=21, user_id=21, destiny="screen")
    await store.set_data(screen, {"message": 1})
    await store.set_data(K, {"resume": "keep"})
    now = datetime.now(UTC)
    # Simulate an old binary writing a new envelope after a rollout or rollback.
    async with payment_db.begin() as session:
        await session.execute(
            update(TelegramFSMState)
            .where(TelegramFSMState.destiny == "default")
            .values(
                created_at=now - timedelta(days=31),
                updated_at=now + timedelta(seconds=1),
                data_ciphertext=cipher().encrypt_json(
                    ContentPurpose.TELEGRAM_FSM_DATA, {**DRAFT, "resume": "keep"}
                ),
            )
        )
    assert await store.get_data(K) == {"resume": "keep"}
    assert (await run_once(payment_db, DeploymentSettings())).retention == RetentionResult(1, 1)
    assert (await run_once(payment_db, DeploymentSettings())).retention == RetentionResult(0, 0)
    assert await store.get_data(screen) == {"message": 1}
    assert await store.get_data(K) == {"resume": "keep"}
    record = await fetch(payment_db)
    assert record.data_ciphertext and cipher().decrypt_json(
        ContentPurpose.TELEGRAM_FSM_DATA, record.data_ciphertext
    ) == {"resume": "keep"}


async def test_locked_draft_does_not_block_cleanup_or_erase_new_text(payment_db: Sessions) -> None:
    other = StorageKey(bot_id=1, chat_id=22, user_id=22)
    store = await pending(payment_db)
    await pending(payment_db, other)
    now = datetime.now(UTC)
    async with payment_db.begin() as session:
        await session.execute(update(TelegramFSMState).values(draft_expires_at=now))
    async with payment_db.begin() as writer:
        await writer.scalar(
            select(TelegramFSMState).where(TelegramFSMState.user_id == 21).with_for_update()
        )
        async with payment_db() as sweep:
            assert await asyncio.wait_for(
                cleanup_expired_source(sweep, batch_size=1), timeout=5
            ) == RetentionResult(1, 1)
    await store.update_data(K, {DRAFT_QUESTION_KEY: "Новый запрос"})
    assert (await run_once(payment_db, DeploymentSettings())).retention == RetentionResult(0, 0)
    assert (await store.get_data(K))[DRAFT_QUESTION_KEY] == "Новый запрос"
    assert await store.get_data(other) == {}


@pytest.mark.parametrize("legacy", [True, False])
@pytest.mark.parametrize("bad_shape", [True, False])
async def test_unreadable_due_draft_cannot_block_dispatch_or_explicit_reset(
    payment_db: Sessions, legacy: bool, bad_shape: bool
) -> None:
    store = await pending(payment_db)
    state = FSMContext(storage=store, key=K)
    broken = (
        cipher().encrypt_json(ContentPurpose.TELEGRAM_FSM_DATA, []) if bad_shape else b"unreadable"
    )
    now = datetime.now(UTC)
    async with payment_db.begin() as session:
        await session.execute(
            update(TelegramFSMState).values(
                created_at=now - timedelta(days=32),
                updated_at=now,
                draft_checked_at=None if legacy else now,
                draft_expires_at=None if legacy else now,
                data_ciphertext=broken,
            )
        )
    # Dispatcher loads raw state before Stars, whose optional resume reads data.
    assert await state.get_state() is None
    assert await state.get_data() == {}
    with pytest.raises((SensitiveContentError, InvalidFSMDataError)):
        await state.update_data(step=1)
    assert (await fetch(payment_db)).data_ciphertext == broken
    await state.clear()
    async with payment_db() as session:
        assert await session.scalar(select(TelegramFSMState)) is None
    assert await (await pending(payment_db)).get_data(K) == DRAFT


async def test_invalid_envelope_does_not_starve_the_next_draft(payment_db: Sessions) -> None:
    await pending(payment_db)
    other = StorageKey(bot_id=1, chat_id=22, user_id=22)
    await pending(payment_db, other)
    now = datetime.now(UTC)
    async with payment_db.begin() as session:
        await session.execute(
            update(TelegramFSMState).values(
                draft_expires_at=now, updated_at=now - timedelta(days=1)
            )
        )
        await session.execute(
            update(TelegramFSMState)
            .where(TelegramFSMState.user_id == 21)
            .values(data_ciphertext=b"unreadable", updated_at=now - timedelta(days=2))
        )
    async with payment_db() as sweep:
        assert await cleanup_expired_source(sweep, batch_size=1) == RetentionResult(1, 0)
        assert await cleanup_expired_source(sweep, batch_size=1) == RetentionResult(1, 1)
    assert (await fetch(payment_db)).data_ciphertext == b"unreadable"


@pytest.mark.parametrize(
    "action", ["onboarding:consent", "onboarding:consent:astro", "onboarding:consent:love"]
)
async def test_old_approval_after_sweep_cannot_grant_consent(
    action: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    state = AsyncMock()
    state.get_state.return_value = None
    state.get_data.return_value = {}
    event = CallbackQuery(
        id="test",
        from_user=User(id=21, is_bot=False, first_name="Test"),
        chat_instance="private",
        data=action,
    )
    answer = AsyncMock()
    monkeypatch.setattr(CallbackQuery, "answer", answer)
    handle = AsyncMock()
    await FollowUpNavigationMiddleware()(handle, event, {"state": state})
    handle.assert_not_awaited()
    answer.assert_awaited_once()


async def test_profile_intake_keeps_original_deadline_and_only_drops_draft_fields(
    payment_db: Sessions,
) -> None:
    store = await pending(payment_db)
    due = (await fetch(payment_db)).draft_expires_at
    assert due is not None
    await store.set_data(K, {DRAFT_QUESTION_KEY: Q, "forecast_choice": "button"})
    await store.set_data(K, {ROUTED_QUESTION: Q, "topic": "month_forecast"})
    await store.set_state(K, HoroscopeStates.waiting_for_birth_place)
    await store.update_data(K, {"birth_date": "2001-02-03", "resume": "keep"})
    assert (await fetch(payment_db)).draft_expires_at == due
    async with payment_db() as session:
        assert await cleanup_expired_source(session, now=due) == RetentionResult(1, 1)
    assert await store.get_data(K) == {"resume": "keep"}
    assert await store.get_state(K) is None


@pytest.mark.parametrize(
    "action", ["oracle:consent:auto", "onboarding:consent", "oracle:forecast:stale:week_forecast"]
)
async def test_group_callbacks_still_reach_the_private_chat_link(action: str) -> None:
    event = CallbackQuery(
        id="test",
        from_user=User(id=21, is_bot=False, first_name="Test"),
        chat_instance="group",
        data=action,
        message=Message(
            message_id=3, date=datetime.now(UTC), chat=Chat(id=-1337, type="supergroup")
        ),
    )
    handle = AsyncMock()
    state = AsyncMock()
    data = {"state": state, "raw_state": None}
    await FollowUpNavigationMiddleware()(handle, event, data)
    handle.assert_awaited_once_with(event, data)
    state.get_data.assert_not_awaited()
