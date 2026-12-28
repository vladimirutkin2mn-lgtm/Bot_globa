"""Paid session expiry erases dialogue but keeps the purchase and the full reading."""

import asyncio
from datetime import UTC, datetime, timedelta
from uuid import UUID

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.db.models import CreditTransaction
from app.db.reading_followups import ReadingFollowUp
from app.db.reading_models import Reading, ReadingPrivateContent
from app.deployment import DeploymentSettings
from app.services.credits_service import CreditsService
from app.services.data_deletion import DataDeletionOutcome
from app.services.monetized_reading import MonetizedReadingService
from app.services.reading_followup import ReadingFollowUpService, ReadingFollowUpStatus
from app.services.reading_story import ReadingStoryService
from app.services.retention import RetentionResult, cleanup_expired_source
from app.services.sensitive_content import AESGCMSensitiveContentCipher
from app.workers.maintenance import run_once
from tests.test_monetized_reading_postgres import PRICE, _ready_reading
from tests.test_reading_account_deletion_postgres import _delete_account
from tests.test_reading_followup_postgres import (
    AnalyticsRecorder,
    PausedLLM,
    SequenceLLM,
    _expire_lease,
    answer_payload,
    paid_reading,
    service,
)

pytestmark = pytest.mark.postgres
type Sessions = async_sessionmaker[AsyncSession]


async def _expire(db: Sessions, reading_id: UUID, *, days: int = 1) -> datetime:
    async with db.begin() as session:
        reading = await session.get(Reading, reading_id)
        assert reading is not None
        reading.updated_at = datetime.now(UTC) - timedelta(days=days)
        return reading.updated_at + timedelta(hours=24)


async def _row(db: Sessions, reading_id: UUID) -> ReadingFollowUp:
    async with db() as session:
        return (
            await session.scalars(
                select(ReadingFollowUp).where(ReadingFollowUp.reading_id == reading_id)
            )
        ).one()


async def test_dialogue_expires_at_paid_deadline_without_touching_access(
    payment_db: Sessions,
) -> None:
    user, readings, reading = await _ready_reading(payment_db, telegram_user_id=897101)
    credits = CreditsService(payment_db)
    await credits.grant(user.id, PRICE * 2, "followup-expiry")
    paid = MonetizedReadingService(payment_db, credits, readings, PRICE)
    initial = await paid.unlock_full(reading.id, user.id)
    assert initial.newly_unlocked
    cipher = AESGCMSensitiveContentCipher(f"paid-reading-key-{user.telegram_user_id}")
    stories = ReadingStoryService(payment_db, cipher)
    llm = SequenceLLM(answer_payload(), answer_payload(), answer_payload())
    followups = ReadingFollowUpService(payment_db, cipher, llm, AnalyticsRecorder(), "fake", "test")
    deadline = (await followups.inspect(reading.id, user.id)).session_expires_at
    assert deadline is not None
    story = await stories.create(user.id, "История")
    await stories.link_reading(user.id, story.id, reading.id)
    assert not (await paid.unlock_full(reading.id, user.id)).newly_unlocked
    for i in range(3):
        answer = await followups.ask(reading.id, user.id, f"Что учесть в варианте {i}?")
        assert answer.status is ReadingFollowUpStatus.COMPLETED
        assert answer.session_expires_at == deadline

    cutoff = await _expire(payment_db, reading.id)
    async with payment_db() as session:
        before = await cleanup_expired_source(session, now=cutoff - timedelta(microseconds=1))
        assert before == RetentionResult(0, 0)
        assert await cleanup_expired_source(session, now=cutoff, dry_run=True) == RetentionResult(
            1, 0
        )
    original = await _row(payment_db, reading.id)
    assert original.question_ciphertext and original.answer_ciphertext
    assert (await followups.inspect(reading.id, user.id)).view is None
    async with payment_db() as session:
        assert await cleanup_expired_source(session, now=cutoff) == RetentionResult(1, 1)
        assert await cleanup_expired_source(session, now=cutoff) == RetentionResult(0, 0)
        spend = (
            await session.scalars(
                select(CreditTransaction).where(CreditTransaction.reading_id == reading.id)
            )
        ).one()
        stored = await session.get(Reading, reading.id)
        assert stored is not None and stored.full_access_transaction_id == spend.id
        assert spend.amount == -PRICE and spend.type == "spend"

    row = await _row(payment_db, reading.id)
    assert row.question_ciphertext is None and row.answer_ciphertext is None
    assert row.completed_at is None
    assert row.reservation_count == 3 and row.llm_attempt_count == 3
    assert (
        await followups.ask(reading.id, user.id, "Ещё вопрос?")
    ).status is ReadingFollowUpStatus.EXPIRED
    assert llm.calls == 3
    reopened = await paid.unlock_full(reading.id, user.id)
    assert not reopened.newly_unlocked and reopened.result == initial.result
    assert await credits.balance(user.id) == PRICE
    assert (await stories.get(user.id, story.id)).reading_ids == (reading.id,)
    await readings.delete_owned(reading.id, user.id)
    async with payment_db() as session:
        assert await session.get(ReadingFollowUp, row.id) is None


@pytest.mark.parametrize("days", [31, 365])
async def test_abandoned_claim_keeps_only_completed_count(payment_db: Sessions, days: int) -> None:
    owner, rid = await paid_reading(payment_db)
    followups = service(payment_db, SequenceLLM(answer_payload()))
    assert (await followups.ask(rid, owner, "Что важно?")).remaining_questions == 2
    assert (await followups._reserve(rid, owner, "Почему?")).claim_id
    await _expire_lease(payment_db, rid)
    async with payment_db() as session:
        assert (await cleanup_expired_source(session)).cleared == 0
    await _expire(payment_db, rid, days=days)
    config = DeploymentSettings(maintenance_batch_size=1)
    assert (await run_once(payment_db, config)).retention == RetentionResult(1, 1)
    assert (await run_once(payment_db, config)).retention == RetentionResult(0, 0)
    row = await _row(payment_db, rid)
    assert row.reservation_count == 1
    assert row.question_ciphertext is None and row.answer_ciphertext is None
    assert row.claim_id is None and row.lease_until is None
    current = await followups.inspect(rid, owner)
    assert current.status is ReadingFollowUpStatus.EXPIRED and current.remaining_questions == 2


async def test_cleanup_fences_late_model_response(payment_db: Sessions) -> None:
    owner, rid = await paid_reading(payment_db)
    llm = PausedLLM(answer_payload())
    followups = service(payment_db, llm)
    async with asyncio.timeout(10), asyncio.TaskGroup() as tasks:
        pending = tasks.create_task(followups.ask(rid, owner, "Что важно?"))
        await llm.started.wait()
        await _expire(payment_db, rid)
        async with payment_db() as session:
            assert (await cleanup_expired_source(session)).cleared == 1
        llm.resume.set()
    assert pending.result().view is None
    row = await _row(payment_db, rid)
    assert row.question_ciphertext is None and row.answer_ciphertext is None
    assert row.claim_id is None and row.reservation_count == 0


async def test_cleanup_shares_budget_and_skips_locked_rows(payment_db: Sessions) -> None:
    owner, rid = await paid_reading(payment_db)
    followups = service(payment_db, SequenceLLM(answer_payload()))
    assert (await followups.ask(rid, owner, "Что важно?")).view is not None
    await _expire(payment_db, rid)
    async with payment_db.begin() as session:
        source = await session.get(ReadingPrivateContent, rid)
        assert source is not None
        source.question_ciphertext = b"expired-source"
        source.content_delete_after = datetime.now(UTC)
    config = DeploymentSettings(maintenance_batch_size=1)
    assert (await run_once(payment_db, config)).retention == RetentionResult(1, 1)
    row = await _row(payment_db, rid)
    assert row.answer_ciphertext is not None
    for model, key in ((Reading, rid), (ReadingFollowUp, row.id)):
        async with asyncio.timeout(5), payment_db.begin() as session:
            await session.get(model, key, with_for_update=True)
            assert (await run_once(payment_db, config)).retention == RetentionResult(0, 0)
    assert (await run_once(payment_db, config)).retention == RetentionResult(1, 1)
    assert (await _row(payment_db, rid)).answer_ciphertext is None


async def test_account_deletion_purges_active_session_without_waiting_for_cleanup(
    payment_db: Sessions,
) -> None:
    owner, rid = await paid_reading(payment_db)
    followups = service(payment_db, SequenceLLM(answer_payload()))
    assert (await followups.ask(rid, owner, "Что важно?")).view is not None
    row = await _row(payment_db, rid)
    assert await _delete_account(payment_db, owner) is DataDeletionOutcome.DELETED
    assert (await followups.inspect(rid, owner)).view is None
    async with payment_db() as session:
        assert await session.get(ReadingFollowUp, row.id) is None
        assert await session.scalar(
            select(CreditTransaction.id).where(CreditTransaction.reading_id == rid)
        )
        assert await cleanup_expired_source(session) == RetentionResult(0, 0)
