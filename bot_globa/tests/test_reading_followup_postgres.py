"""Real-PostgreSQL concurrency, release and grounding invariants for reading follow-ups."""

import asyncio
import json
import os
from collections.abc import AsyncIterator, Mapping
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.db.analytics import AnalyticsEvent
from app.db.base import Base
from app.db.models import CreditTransaction, User
from app.db.reading_followups import ReadingFollowUp
from app.db.reading_models import Persona, Reading, ReadingPrivateContent
from app.providers.analytics import PRODUCT_EVENT_TAXONOMY_VERSION, OracleProductEvent
from app.providers.analytics_postgres import PostgresAnalyticsClient
from app.providers.llm.base import LLMCompletion, LLMRequest, LLMTimeoutError
from app.services.reading_followup import ReadingFollowUpService, ReadingFollowUpStatus
from app.services.sensitive_content import AESGCMSensitiveContentCipher, ContentPurpose

pytestmark = pytest.mark.postgres

CIPHER_KEY = "reading-followup-test-key-material"


class AnalyticsRecorder:
    def __init__(self) -> None:
        self.events: list[tuple[str | None, str, Mapping[str, str] | None]] = []

    async def track(
        self,
        user_id: str | None,
        event: str,
        properties: Mapping[str, str] | None = None,
    ) -> None:
        self.events.append((user_id, event, properties))


def answer_payload(refs: list[str] | None = None) -> str:
    return json.dumps(
        {
            "answer": "Разбор уже описывает этот паттерн; опирайтесь на названный шаг.",
            "reading_refs": refs if refs is not None else ["title", "patterns.0"],
            "limitations": ["Ответ основан только на созданном разборе."],
            "safety": {"high_risk_detected": False, "categories": []},
        },
        ensure_ascii=False,
    )


class SlowLLM:
    def __init__(self) -> None:
        self.calls = 0

    async def generate_structured(self, request: LLMRequest) -> LLMCompletion:
        del request
        self.calls += 1
        await asyncio.sleep(0.2)
        return LLMCompletion(answer_payload(), "fake", "fake-model", "request-1", 10, 20, 30)


class SequenceLLM:
    def __init__(self, *outputs: str | Exception) -> None:
        self.outputs = list(outputs)
        self.calls = 0
        self.requests: list[LLMRequest] = []

    async def generate_structured(self, request: LLMRequest) -> LLMCompletion:
        self.calls += 1
        self.requests.append(request)
        output = self.outputs.pop(0)
        if isinstance(output, Exception):
            raise output
        return LLMCompletion(output, "fake", "fake-model", f"request-{self.calls}", 1, 2, 3)


class PausedLLM(SequenceLLM):
    def __init__(self, output: str | Exception) -> None:
        super().__init__(output)
        self.started = asyncio.Event()
        self.resume = asyncio.Event()

    async def generate_structured(self, request: LLMRequest) -> LLMCompletion:
        self.started.set()
        await self.resume.wait()
        return await super().generate_structured(request)


@pytest.fixture
async def followup_db() -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    url = os.getenv("TEST_DATABASE_URL")
    if not url:
        pytest.skip("TEST_DATABASE_URL is required")
    engine = create_async_engine(url)
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.drop_all)
        await connection.run_sync(Base.metadata.create_all)
    yield async_sessionmaker(engine, expire_on_commit=False)
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.drop_all)
    await engine.dispose()


def reading_result_payload() -> dict[str, object]:
    return {
        "title": "Взвешенный взгляд на выбор",
        "opening": "Расклад описывает направление, компромиссы и практическую паузу.",
        "symbols": [],
        "patterns": ["Срочность стоит отделить от важности."],
        "possible_scenarios": [
            {
                "scenario": "Короткая пауза делает компромиссы понятнее.",
                "conditions": ["Выпишите обратимые части каждого варианта."],
            }
        ],
        "reflection_questions": ["Какую ценность важнее сохранить?"],
        "practical_step": "Запишите один обратимый следующий шаг для каждого варианта.",
        "uncertainty_note": "Карты не определяют внешние события и не дают гарантий.",
        "share_card": {
            "headline": "Выбор просит осознанного направления",
            "short_text": "Отделите срочное от важного.",
        },
        "safety": {"high_risk_detected": False, "categories": []},
    }


async def paid_reading(
    sessions: async_sessionmaker[AsyncSession],
    *,
    access: str = "full",
    status: str = "full_ready",
) -> tuple[UUID, UUID]:
    cipher = AESGCMSensitiveContentCipher(CIPHER_KEY)
    async with sessions.begin() as session:
        user = User(telegram_user_id=uuid4().int % 10**12, first_name="ReadingFollowUp")
        persona = Persona(
            code=f"tarot_reader_{uuid4().hex[:6]}",
            display_name="Tarot Reader",
            prompt_version="tarot-reader-v2",
            schema_version="reading-result-v1",
        )
        session.add_all((user, persona))
        await session.flush()
        reading = Reading(
            user_id=user.id,
            persona_id=persona.id,
            topic="decision",
            status="draft",
            access_level="none",
            cost_units=0,
            engine_version="tarot-symbolic-v1",
            prompt_version="tarot-reader-v2",
            schema_version="reading-result-v1",
        )
        session.add(reading)
        await session.flush()
        spend = CreditTransaction(
            user_id=user.id,
            type="spend",
            amount=-1,
            idempotency_key=f"reading_full_access:{reading.id}",
            reading_id=reading.id,
        )
        session.add(spend)
        await session.flush()
        session.add(
            ReadingPrivateContent(
                reading_id=reading.id,
                result_ciphertext=cipher.encrypt_json(
                    ContentPurpose.READING_RESULT,
                    reading_result_payload(),
                ),
            )
        )
        reading.status = status
        reading.generated_at = datetime.now(UTC)
        reading.access_level = access
        reading.cost_units = 1 if access == "full" else 0
        reading.full_access_transaction_id = spend.id if access == "full" else None
        return user.id, reading.id


def service(
    sessions: async_sessionmaker[AsyncSession],
    llm: SlowLLM | SequenceLLM,
) -> ReadingFollowUpService:
    return ReadingFollowUpService(
        sessions,
        AESGCMSensitiveContentCipher(CIPHER_KEY),
        llm,
        AnalyticsRecorder(),
        "fake",
        "fake-model",
        lease_seconds=2,
    )


async def test_concurrent_requests_make_one_llm_call_and_consume_once(
    followup_db: async_sessionmaker[AsyncSession],
) -> None:
    user_id, reading_id = await paid_reading(followup_db)
    llm = SlowLLM()
    followups = service(followup_db, llm)

    outcomes = await asyncio.gather(
        followups.ask(reading_id, user_id, "Что здесь главное?"),
        followups.ask(reading_id, user_id, "Что здесь главное?"),
    )

    statuses = sorted(outcome.status.value for outcome in outcomes)
    assert statuses == ["completed", "processing"]
    assert llm.calls == 1
    async with followup_db() as session:
        rows = await session.scalar(
            select(func.count())
            .select_from(ReadingFollowUp)
            .where(ReadingFollowUp.reading_id == reading_id)
        )
        row = await session.scalar(
            select(ReadingFollowUp).where(ReadingFollowUp.reading_id == reading_id)
        )
    assert rows == 1
    assert row is not None
    assert row.status == "completed"
    assert row.claim_id is None


async def _expire_lease(sessions: async_sessionmaker[AsyncSession], reading_id: UUID) -> None:
    async with sessions.begin() as session:
        row = await session.scalar(
            select(ReadingFollowUp).where(ReadingFollowUp.reading_id == reading_id)
        )
        assert row is not None and row.status == "reserved"
        row.lease_until = datetime.now(UTC) - timedelta(seconds=1)


@pytest.mark.parametrize("answered", [0, 1, 2])
async def test_abandoned_followup_retries_the_same_slot_once(
    followup_db: async_sessionmaker[AsyncSession], answered: int
) -> None:
    user_id, reading_id = await paid_reading(followup_db)
    followups = service(followup_db, SequenceLLM(*([answer_payload()] * answered)))
    for _ in range(answered):
        result = await followups.ask(reading_id, user_id, "Что здесь главное?")
        assert result.status is ReadingFollowUpStatus.COMPLETED

    # A worker dies immediately after committing the reservation. No failure handler runs.
    interrupted = await followups._reserve(reading_id, user_id, "Какие есть варианты?")
    assert interrupted.claim_id is not None
    await _expire_lease(followup_db, reading_id)
    llm = PausedLLM(answer_payload())
    restarted = service(followup_db, llm)
    stranger = await restarted.ask(reading_id, uuid4(), "Что можно изменить?")
    assert stranger.status is ReadingFollowUpStatus.NOT_ELIGIBLE
    for _ in range(2):
        available = await restarted.inspect(reading_id, user_id)
        assert available.status is ReadingFollowUpStatus.READY
        assert available.remaining_questions == 3 - answered

    async with asyncio.timeout(10), asyncio.TaskGroup() as tasks:
        retry = tasks.create_task(restarted.ask(reading_id, user_id, "Какие есть варианты?"))
        await llm.started.wait()
        competing = await restarted.ask(reading_id, user_id, "Что можно изменить?")
        assert competing.status is ReadingFollowUpStatus.PROCESSING
        llm.resume.set()
    result = retry.result()
    assert result.status is ReadingFollowUpStatus.COMPLETED
    assert result.remaining_questions == 2 - answered
    assert result.view is not None and result.view.question == "Какие есть варианты?"
    if answered == 2:
        replay = await restarted.ask(reading_id, user_id, "А четвёртый вопрос?")
        assert replay.idempotent and replay.view == result.view
    assert llm.calls == 1
    async with followup_db() as session:
        assert (
            await session.scalar(
                select(func.count())
                .select_from(CreditTransaction)
                .where(CreditTransaction.reading_id == reading_id)
            )
            == 1
        )


@pytest.mark.parametrize(("reclaimed", "failed"), [(False, False), (True, False), (True, True)])
async def test_late_answer_cannot_consume_or_replay_a_recovered_slot(
    followup_db: async_sessionmaker[AsyncSession], reclaimed: bool, failed: bool
) -> None:
    user_id, reading_id = await paid_reading(followup_db)
    delayed = PausedLLM(LLMTimeoutError("late") if failed else answer_payload())
    original = service(followup_db, delayed)
    restarted = service(followup_db, SequenceLLM(answer_payload()))
    async with asyncio.timeout(10), asyncio.TaskGroup() as tasks:
        late = tasks.create_task(original.ask(reading_id, user_id, "Старый вопрос?"))
        await delayed.started.wait()
        await _expire_lease(followup_db, reading_id)
        if reclaimed:
            replacement = await restarted.ask(reading_id, user_id, "Новый вопрос?")
            assert replacement.status is ReadingFollowUpStatus.COMPLETED
        delayed.resume.set()
    assert late.result().view is None
    current = await restarted.inspect(reading_id, user_id)
    if reclaimed:
        assert late.result().status is ReadingFollowUpStatus.SUPERSEDED
        assert current.view is not None and current.view.question == "Новый вопрос?"
        assert current.remaining_questions == 2
    else:
        assert late.result().status is ReadingFollowUpStatus.FAILED_RELEASED
        assert current.status is ReadingFollowUpStatus.READY
        assert current.remaining_questions == 3


async def test_expired_lease_cannot_extend_the_paid_day(
    followup_db: async_sessionmaker[AsyncSession],
) -> None:
    user_id, reading_id = await paid_reading(followup_db)
    llm = SequenceLLM(answer_payload())
    followups = service(followup_db, llm)
    await followups._reserve(reading_id, user_id, "Как действовать?")
    await _expire_lease(followup_db, reading_id)
    async with followup_db.begin() as session:
        reading = await session.get(Reading, reading_id)
        assert reading is not None
        reading.updated_at = datetime.now(UTC) - timedelta(hours=24)
    assert (await followups.inspect(reading_id, user_id)).status is ReadingFollowUpStatus.EXPIRED
    result = await followups.ask(reading_id, user_id, "Как действовать?")
    assert result.status is ReadingFollowUpStatus.EXPIRED
    assert llm.calls == 0


async def test_session_expiring_during_generation_discards_the_unfinished_question(
    followup_db: async_sessionmaker[AsyncSession],
) -> None:
    user_id, reading_id = await paid_reading(followup_db)
    llm = PausedLLM(answer_payload())
    followups = service(followup_db, llm)
    async with asyncio.timeout(10), asyncio.TaskGroup() as tasks:
        pending = tasks.create_task(followups.ask(reading_id, user_id, "Что важно учесть?"))
        await llm.started.wait()
        async with followup_db.begin() as session:
            reading = await session.get(Reading, reading_id)
            assert reading is not None
            reading.updated_at = datetime.now(UTC) - timedelta(hours=24)
        llm.resume.set()
    assert pending.result().status is ReadingFollowUpStatus.EXPIRED
    assert pending.result().view is None
    async with followup_db() as session:
        row = await session.scalar(
            select(ReadingFollowUp).where(ReadingFollowUp.reading_id == reading_id)
        )
        assert row is not None and row.status == "available"
        assert row.claim_id is None and row.lease_until is None
        assert row.question_ciphertext is None and row.answer_ciphertext is None
        assert row.reservation_count == 0
    assert (await followups.inspect(reading_id, user_id)).status is ReadingFollowUpStatus.EXPIRED


async def test_technical_failure_releases_entitlement_for_retry(
    followup_db: async_sessionmaker[AsyncSession],
) -> None:
    user_id, reading_id = await paid_reading(followup_db)
    followups = service(followup_db, SequenceLLM(LLMTimeoutError("slow")))

    failed = await followups.ask(reading_id, user_id, "Что делать дальше?")

    assert failed.status is ReadingFollowUpStatus.FAILED_RELEASED
    assert failed.failure_code == "llm_timeout"
    async with followup_db() as session:
        row = await session.scalar(
            select(ReadingFollowUp).where(ReadingFollowUp.reading_id == reading_id)
        )
    assert row is not None
    assert row.status == "available"
    assert row.question_ciphertext is None
    assert row.answer_ciphertext is None

    retried = await service(followup_db, SequenceLLM(answer_payload())).ask(
        reading_id, user_id, "Что делать дальше?"
    )

    assert retried.status is ReadingFollowUpStatus.COMPLETED


async def test_followup_events_record_each_outcome_once_per_reading_without_text(
    followup_db: async_sessionmaker[AsyncSession],
) -> None:
    user_id, reading_id = await paid_reading(followup_db)
    llm = SequenceLLM(LLMTimeoutError("private failure"), answer_payload(), answer_payload())
    followups = ReadingFollowUpService(
        followup_db,
        AESGCMSensitiveContentCipher(CIPHER_KEY),
        llm,
        PostgresAnalyticsClient(followup_db),
        "fake",
        "fake-model",
        prompt_version="reading_followup_v3",
    )
    question = "Как это связано с моей поездкой?"
    denied = await followups.ask(reading_id, uuid4(), question)
    assert denied.status is ReadingFollowUpStatus.NOT_ELIGIBLE
    failed = await followups.ask(reading_id, user_id, question)
    assert failed.status is ReadingFollowUpStatus.FAILED_RELEASED
    for remaining in (2, 1):
        result = await followups.ask(reading_id, user_id, question)
        assert result.status is ReadingFollowUpStatus.COMPLETED
        assert result.remaining_questions == remaining
    await followups.inspect(reading_id, user_id)
    assert llm.calls == 3
    async with followup_db() as session:
        events = (await session.scalars(select(AnalyticsEvent))).all()
    common = {
        "event_version": PRODUCT_EVENT_TAXONOMY_VERSION,
        "reading_id": str(reading_id),
        "followup_version": "reading_followup_v3",
    }
    assert len(events) == 2
    assert all(event.subject_id == str(user_id) for event in events)
    assert {event.event_name: event.properties for event in events} == {
        OracleProductEvent.READING_FOLLOWUP_FAILED.value: {**common, "failure_code": "llm_timeout"},
        OracleProductEvent.READING_FOLLOWUP_COMPLETED.value: common,
    }


@pytest.mark.parametrize(("invalid", "code"), [(True, "claim_expired"), (False, "lease_expired")])
async def test_late_followup_records_only_the_released_failure(
    followup_db: async_sessionmaker[AsyncSession], invalid: bool, code: str
) -> None:
    user_id, reading_id = await paid_reading(followup_db)
    llm = PausedLLM("{}" if invalid else answer_payload())
    analytics = AnalyticsRecorder()
    followups = ReadingFollowUpService(
        followup_db,
        AESGCMSensitiveContentCipher(CIPHER_KEY),
        llm,
        analytics,
        "fake",
        "fake-model",
    )
    async with asyncio.timeout(10), asyncio.TaskGroup() as tasks:
        late = tasks.create_task(followups.ask(reading_id, user_id, "Что теперь?"))
        await llm.started.wait()
        await _expire_lease(followup_db, reading_id)
        llm.resume.set()
    assert late.result().status is ReadingFollowUpStatus.FAILED_RELEASED
    assert (await followups.inspect(reading_id, user_id)).remaining_questions == 3
    assert len(analytics.events) == 1
    _, event, props = analytics.events[0]
    assert event == OracleProductEvent.READING_FOLLOWUP_FAILED.value
    assert props is not None and props["failure_code"] == code


async def test_analytics_failure_cannot_change_the_followup_outcome(
    followup_db: async_sessionmaker[AsyncSession],
) -> None:
    class FailingAnalytics(AnalyticsRecorder):
        async def track(
            self, user_id: str | None, event: str, properties: Mapping[str, str] | None = None
        ) -> None:
            await super().track(user_id, event, properties)
            raise RuntimeError("offline")

    user_id, reading_id = await paid_reading(followup_db)
    analytics = FailingAnalytics()
    followups = ReadingFollowUpService(
        followup_db,
        AESGCMSensitiveContentCipher(CIPHER_KEY),
        SequenceLLM(LLMTimeoutError("slow"), answer_payload()),
        analytics,
        "fake",
        "fake-model",
    )
    failed = await followups.ask(reading_id, user_id, "Что делать дальше?")
    assert failed.status is ReadingFollowUpStatus.FAILED_RELEASED
    retried = await followups.ask(reading_id, user_id, "Что делать дальше?")
    assert retried.status is ReadingFollowUpStatus.COMPLETED
    assert retried.remaining_questions == 2
    assert (await followups.inspect(reading_id, user_id)).view == retried.view
    assert [event for _, event, _ in analytics.events] == [
        OracleProductEvent.READING_FOLLOWUP_FAILED.value,
        OracleProductEvent.READING_FOLLOWUP_COMPLETED.value,
    ]


async def test_soft_delete_purges_encrypted_followup_history(
    followup_db: async_sessionmaker[AsyncSession],
) -> None:
    user_id, reading_id = await paid_reading(followup_db)
    completed = await service(followup_db, SequenceLLM(answer_payload())).ask(
        reading_id, user_id, "Что здесь главное?"
    )
    assert completed.status is ReadingFollowUpStatus.COMPLETED

    # Mirror the field resets the real deletion path performs, so the trigger sees a
    # genuine soft delete rather than a hand-crafted row.
    async with followup_db.begin() as session:
        reading = await session.get(Reading, reading_id)
        assert reading is not None
        reading.status = "deleted"
        reading.access_level = "none"
        reading.generation_started_at = None
        reading.generated_at = None
        reading.failure_code = None
        reading.deleted_at = datetime.now(UTC)

    async with followup_db() as session:
        remaining = await session.scalar(
            select(func.count())
            .select_from(ReadingFollowUp)
            .where(ReadingFollowUp.reading_id == reading_id)
        )
    assert remaining == 0


async def test_an_answer_citing_a_section_the_reading_lacks_is_refused(
    followup_db: async_sessionmaker[AsyncSession],
) -> None:
    """symbols.0 does not exist in this reading, so the answer must not survive."""
    user_id, reading_id = await paid_reading(followup_db)
    llm = SequenceLLM(answer_payload(["symbols.0"]), answer_payload(["symbols.0"]))
    followups = service(followup_db, llm)

    outcome = await followups.ask(reading_id, user_id, "Что говорят карты?")

    assert outcome.status is ReadingFollowUpStatus.FAILED_RELEASED
    assert outcome.failure_code == "invalid_model_output"
    assert llm.calls == 2
    async with followup_db() as session:
        row = await session.scalar(
            select(ReadingFollowUp).where(ReadingFollowUp.reading_id == reading_id)
        )
    assert row is not None
    assert row.status == "available"
    assert row.answer_ciphertext is None


async def test_a_repair_attempt_recovers_a_wrongly_cited_answer(
    followup_db: async_sessionmaker[AsyncSession],
) -> None:
    user_id, reading_id = await paid_reading(followup_db)
    llm = SequenceLLM(answer_payload(["reply_suggestions.0"]), answer_payload())
    followups = service(followup_db, llm)

    outcome = await followups.ask(reading_id, user_id, "Что здесь главное?")

    assert outcome.status is ReadingFollowUpStatus.COMPLETED
    assert llm.calls == 2
    assert llm.requests[1].repair
    assert "reading_refs" in llm.requests[1].user_prompt


async def test_a_preview_only_reading_has_no_followup_entitlement(
    followup_db: async_sessionmaker[AsyncSession],
) -> None:
    user_id, reading_id = await paid_reading(followup_db, access="preview", status="preview_ready")
    llm = SequenceLLM(answer_payload())

    outcome = await service(followup_db, llm).ask(reading_id, user_id, "Что здесь главное?")

    assert outcome.status is ReadingFollowUpStatus.NOT_ELIGIBLE
    assert llm.calls == 0
    async with followup_db() as session:
        rows = await session.scalar(
            select(func.count())
            .select_from(ReadingFollowUp)
            .where(ReadingFollowUp.reading_id == reading_id)
        )
    assert rows == 0


async def test_session_allows_three_questions_and_stops_before_a_fourth_llm_call(
    followup_db: async_sessionmaker[AsyncSession],
) -> None:
    user_id, reading_id = await paid_reading(followup_db)
    llm = SequenceLLM(answer_payload(), answer_payload(), answer_payload())
    followups = service(followup_db, llm)

    first = await followups.ask(reading_id, user_id, "Что здесь главное?")
    second = await followups.ask(reading_id, user_id, "А если иначе?")
    third = await followups.ask(reading_id, user_id, "Что ещё важно учесть?")
    fourth = await followups.ask(reading_id, user_id, "И ещё один вопрос?")

    assert first.status is ReadingFollowUpStatus.COMPLETED
    assert first.remaining_questions == 2
    assert second.status is ReadingFollowUpStatus.COMPLETED
    assert second.remaining_questions == 1
    assert second.view is not None
    assert second.view.question == "А если иначе?"
    assert third.status is ReadingFollowUpStatus.COMPLETED
    assert third.remaining_questions == 0
    assert third.view is not None
    assert third.view.question == "Что ещё важно учесть?"
    assert fourth.status is ReadingFollowUpStatus.COMPLETED
    assert fourth.remaining_questions == 0
    assert fourth.idempotent
    assert fourth.view is not None
    assert fourth.view.question == "Что ещё важно учесть?"
    assert llm.calls == 3
    async with followup_db() as session:
        row = await session.scalar(
            select(ReadingFollowUp).where(ReadingFollowUp.reading_id == reading_id)
        )
    assert row is not None
    assert row.reservation_count == 3


async def test_the_stored_question_and_answer_are_encrypted_at_rest(
    followup_db: async_sessionmaker[AsyncSession],
) -> None:
    user_id, reading_id = await paid_reading(followup_db)
    marker = "частный-вопрос-не-должен-утечь"

    await service(followup_db, SequenceLLM(answer_payload())).ask(reading_id, user_id, marker)

    async with followup_db() as session:
        row = await session.scalar(
            select(ReadingFollowUp).where(ReadingFollowUp.reading_id == reading_id)
        )
    assert row is not None
    assert row.question_ciphertext is not None
    assert marker.encode() not in row.question_ciphertext
    assert row.completed_at is not None
    assert row.completed_at <= datetime.now(UTC)
