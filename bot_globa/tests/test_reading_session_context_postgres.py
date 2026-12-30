"""Context belongs to this paid session and is never a second source of reading facts."""

import asyncio
import json
from uuid import UUID, uuid4

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.db.reading_followups import ReadingFollowUp
from app.prompts.reading_followup import ReadingFollowUpPromptSet
from app.providers.llm.base import LLMTimeoutError
from app.services.reading_followup import ReadingFollowUpService, ReadingFollowUpStatus
from app.services.reading_service import ReadingService
from app.services.sensitive_content import AESGCMSensitiveContentCipher, ContentPurpose
from tests.test_reading_followup_postgres import (
    CIPHER_KEY,
    AnalyticsRecorder,
    PausedLLM,
    SequenceLLM,
    _expire_lease,
    answer_payload,
    paid_reading,
)

pytestmark = pytest.mark.postgres

type Sessions = async_sessionmaker[AsyncSession]
Q1 = "Спросить о выставке в субботу или в воскресенье?"
A1 = "Предложите два дня на выбор."
Q2 = "А как спросить, если он ответит «позже»?"
A2 = "Можно оставить решение открытым."


def _payload(text: str, *, high_risk: bool = False) -> str:
    payload = json.loads(answer_payload())
    payload["answer"] = text
    payload["safety"]["high_risk_detected"] = high_risk
    if high_risk:
        payload["safety"]["categories"] = ["violence_or_stalking"]
    return json.dumps(payload, ensure_ascii=False)


def _service(
    db: Sessions, llm: SequenceLLM, analytics: AnalyticsRecorder | None = None
) -> ReadingFollowUpService:
    # Parse the exact service variables independently of the production template wording.
    template = "{session_context_json}\n{question_json}"
    return ReadingFollowUpService(
        db,
        AESGCMSensitiveContentCipher(CIPHER_KEY),
        llm,
        analytics or AnalyticsRecorder(),
        "fake",
        "fake-model",
        prompt_version="reading_followup_v3",
        prompt_loader=lambda v: ReadingFollowUpPromptSet(
            v, "test", template, template + "\n{prior_output_json}"
        ),
    )


async def _row(db: Sessions, rid: UUID) -> ReadingFollowUp:
    async with db() as session:
        row = await session.scalar(select(ReadingFollowUp).where(ReadingFollowUp.reading_id == rid))
        assert row is not None
        return row


async def test_context_in_primary_and_repair_is_ordered_bounded_and_explicit(
    payment_db: Sessions,
) -> None:
    uid, rid = await paid_reading(payment_db)
    invalid = 'Ошибка\n["ненадёжный вывод"]'
    llm = SequenceLLM(_payload(A1), invalid, _payload(A2), answer_payload())
    analytics = AnalyticsRecorder()
    svc = _service(payment_db, llm, analytics)
    first = await svc.ask(rid, uid, Q1)
    assert first.view is not None
    second = await svc.ask(
        rid, uid, Q2, include_session_context=True, expected_completed_at=first.view.completed_at
    )
    assert second.view is not None
    third = await _service(payment_db, llm).ask(
        rid,
        uid,
        "А если он откажется?",
        include_session_context=True,
        expected_completed_at=second.view.completed_at,
    )
    assert third.remaining_questions == 0 and third.view is not None
    first_turn = {"question": Q1, "answer": A1}
    second_turn = {"question": Q2, "answer": A2}
    assert [json.loads(req.user_prompt.splitlines()[0]) for req in llm.requests] == [
        [],
        [first_turn],
        [first_turn],
        [first_turn, second_turn],
    ]
    assert llm.requests[2].repair
    # An invalid schema has not passed the safety checks. Keep the approved
    # dialogue for repair, but never reuse an unchecked draft as an example.
    assert json.loads(llm.requests[2].user_prompt.splitlines()[-1]) == "{}"
    assert "ненадёжный вывод" not in llm.requests[2].user_prompt
    assert all(
        str(uid) not in req.user_prompt and str(rid) not in req.user_prompt for req in llm.requests
    )
    assert Q1 not in str(analytics.events) and A1 not in str(analytics.events)
    row = await _row(payment_db, rid)
    assert row.question_ciphertext and Q1.encode() not in row.question_ciphertext
    contents = AESGCMSensitiveContentCipher(CIPHER_KEY).decrypt_json(
        ContentPurpose.READING_FOLLOW_UP_QUESTION, row.question_ciphertext
    )
    assert Q1 not in str(contents) and Q2 not in str(contents)
    assert (await svc.inspect(rid, uid)).view == third.view


async def test_stale_permission_and_opt_out_never_reuse_older_questions(
    payment_db: Sessions,
) -> None:
    uid, rid = await paid_reading(payment_db)
    llm = SequenceLLM(_payload(A1), _payload(A2), answer_payload())
    svc = _service(payment_db, llm)
    first = await svc.ask(rid, uid, Q1)
    assert first.view
    second = await svc.ask(rid, uid, Q2, expected_completed_at=first.view.completed_at)
    assert second.view and Q1 not in llm.requests[1].user_prompt
    for stale in [None, first.view.completed_at]:
        blocked = await svc.ask(
            rid, uid, "Можно?", include_session_context=True, expected_completed_at=stale
        )
        assert blocked.status is ReadingFollowUpStatus.SESSION_CHANGED
    assert llm.calls == 2
    assert (await svc.inspect(rid, uid)).remaining_questions == 1
    await svc.ask(
        rid,
        uid,
        "Что сделать?",
        include_session_context=True,
        expected_completed_at=second.view.completed_at,
    )
    assert json.loads(llm.requests[2].user_prompt.splitlines()[0]) == [
        {"question": Q2, "answer": A2}
    ]


@pytest.mark.parametrize("interrupted", [True, False])
async def test_replay_and_retry_keep_the_last_successful_answer(
    payment_db: Sessions, interrupted: bool
) -> None:
    uid, rid = await paid_reading(payment_db)
    llm = SequenceLLM(_payload(A1))
    svc = _service(payment_db, llm)
    first = await svc.ask(rid, uid, Q1)
    assert first.view
    if interrupted:
        await svc._reserve(rid, uid, "Неоконченный вопрос")
        await _expire_lease(payment_db, rid)
    else:
        llm.outputs.append(LLMTimeoutError("offline"))
        failed = await svc.ask(rid, uid, "Неоконченный вопрос")
        assert failed.status is ReadingFollowUpStatus.FAILED_RELEASED
    svc = _service(payment_db, llm)
    restored = await svc.inspect(rid, uid)
    assert restored.status is ReadingFollowUpStatus.COMPLETED
    assert restored.view == first.view and restored.remaining_questions == 2
    llm.outputs.append(_payload(A2))
    result = await svc.ask(
        rid, uid, Q2, include_session_context=True, expected_completed_at=first.view.completed_at
    )
    assert result.view and result.remaining_questions == 1
    assert Q1 in llm.requests[-1].user_prompt and "Неоконченный" not in llm.requests[-1].user_prompt


async def test_context_never_crosses_owners_or_uses_high_risk_text(payment_db: Sessions) -> None:
    uid, rid = await paid_reading(payment_db)
    llm = SequenceLLM(_payload(A1, high_risk=True), _payload(A2))
    svc = _service(payment_db, llm)
    first = await svc.ask(rid, uid, Q1)
    assert first.view is not None
    assert (await svc.inspect(rid, uid)).view == first.view
    for who, status in [
        (uuid4(), ReadingFollowUpStatus.NOT_ELIGIBLE),
        (uid, ReadingFollowUpStatus.SESSION_CHANGED),
    ]:
        blocked = await svc.ask(
            rid,
            who,
            Q2,
            include_session_context=True,
            expected_completed_at=first.view.completed_at,
        )
        assert blocked.status is status and blocked.view is None
    assert (
        await svc.ask(rid, uid, "хочу умереть")
    ).status is ReadingFollowUpStatus.INVALID_QUESTION
    assert (await svc.inspect(rid, uid)).remaining_questions == 2
    assert llm.calls == 1
    second = await svc.ask(rid, uid, Q2, expected_completed_at=first.view.completed_at)
    assert second.view is not None and A1 not in llm.requests[-1].user_prompt


@pytest.mark.parametrize("deleted", [False, True])
async def test_late_invalid_output_does_not_repair_or_echo_a_different_claim(
    payment_db: Sessions, deleted: bool
) -> None:
    uid, rid = await paid_reading(payment_db)
    first = await _service(payment_db, SequenceLLM(_payload(A1))).ask(rid, uid, Q1)
    assert first.view is not None
    llm = PausedLLM("invalid")
    svc = _service(payment_db, llm)
    async with asyncio.timeout(10), asyncio.TaskGroup() as tasks:
        pending = tasks.create_task(
            svc.ask(
                rid,
                uid,
                Q2,
                include_session_context=True,
                expected_completed_at=first.view.completed_at,
            )
        )
        await llm.started.wait()
        try:
            if deleted:
                await ReadingService(
                    payment_db, AESGCMSensitiveContentCipher(CIPHER_KEY)
                ).delete_owned(rid, uid)
            else:
                await _expire_lease(payment_db, rid)
                replacement = await _service(payment_db, SequenceLLM(_payload(A2))).ask(
                    rid,
                    uid,
                    "Другая формулировка",
                    include_session_context=True,
                    expected_completed_at=first.view.completed_at,
                )
                assert replacement.view is not None and replacement.remaining_questions == 1
        finally:
            llm.resume.set()
    assert (
        pending.result().view is None
        and pending.result().status is ReadingFollowUpStatus.SUPERSEDED
    )
    assert llm.calls == 1
    current = await svc.inspect(rid, uid)
    if deleted:
        assert current.status is ReadingFollowUpStatus.NOT_ELIGIBLE and current.view is None
    else:
        assert current.view is not None and current.view.answer == A2


async def test_legacy_question_replays_and_requires_a_fresh_context_choice(
    payment_db: Sessions,
) -> None:
    uid, rid = await paid_reading(payment_db)
    first = await _service(payment_db, SequenceLLM(_payload(A1))).ask(rid, uid, Q1)
    assert first.view
    cipher = AESGCMSensitiveContentCipher(CIPHER_KEY)
    async with payment_db.begin() as session:
        row = await session.scalar(select(ReadingFollowUp).where(ReadingFollowUp.reading_id == rid))
        assert row
        row.question_ciphertext = cipher.encrypt_json(
            ContentPurpose.READING_FOLLOW_UP_QUESTION, {"question": Q1}
        )
        row.prompt_version = "reading_followup_v2"
    llm = SequenceLLM(_payload(A2))
    svc = _service(payment_db, llm)
    assert (await svc.inspect(rid, uid)).view == first.view
    answer = await svc.ask(rid, uid, Q2)
    assert (
        answer.view
        and Q1 not in llm.requests[-1].user_prompt
        and A1 not in llm.requests[-1].user_prompt
    )
