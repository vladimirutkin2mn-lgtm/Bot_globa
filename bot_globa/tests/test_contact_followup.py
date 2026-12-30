"""Refusal of contact applies to newly generated follow-ups in every practice."""

import json

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.db.reading_models import ReadingPrivateContent
from app.domain.horoscope import AstrologyReadingResult
from app.domain.reading_followup import ReadingFollowUpResult, ReadingFollowUpSemanticError
from app.domain.reading_result import ReadingResult
from app.services.reading_followup import (
    ReadingFollowUpService,
    ReadingFollowUpStatus,
)
from app.services.reading_output_safety import ReadingOutputSafetyError
from app.services.sensitive_content import AESGCMSensitiveContentCipher, ContentPurpose
from tests.horoscope_helpers import sample_fact_bundle, valid_horoscope_payload
from tests.test_reading_followup_postgres import (
    CIPHER_KEY,
    AnalyticsRecorder,
    SequenceLLM,
    answer_payload,
    paid_reading,
    reading_result_payload,
)
from tests.test_reading_generation import _valid_payload

_REFUSAL = "Он попросил больше ему не писать. Что делать с тревогой?"
_ADVICE = "Позвони ему."
_SAFE = "Оставь письмо у себя."


def _draft(advice: str, *, field: str = "answer", ref: str = "title") -> str:
    data = json.loads(answer_payload([ref]))
    data[field] = [advice] if field == "limitations" else advice
    return json.dumps(data, ensure_ascii=False)


@pytest.mark.parametrize(
    ("result", "is_love"),
    [
        pytest.param(ReadingResult.model_validate_json(_valid_payload()), False, id="tarot"),
        pytest.param(ReadingResult.model_validate(reading_result_payload()), True, id="love"),
        pytest.param(
            ReadingResult.model_validate(reading_result_payload()), False, id="reflection"
        ),
        pytest.param(
            AstrologyReadingResult.model_validate_json(
                json.dumps(valid_horoscope_payload(sample_fact_bundle()))
            ),
            False,
            id="astrology",
        ),
    ],
)
@pytest.mark.parametrize("field", ["answer", "limitations"])
def test_refusal_checked_before_references_in_every_practice(
    result: ReadingFollowUpResult, is_love: bool, field: str
) -> None:
    validate = ReadingFollowUpService._validate
    for ref in ("title", "symbols.999"):
        with pytest.raises(ReadingFollowUpSemanticError) as caught:
            validate(_draft(_ADVICE, field=field, ref=ref), result, is_love, True)
        assert isinstance(caught.value.__cause__, ReadingOutputSafetyError)
        assert caught.value.issues == [f"output.{field}:unwanted_contact"]
    assert validate(_draft(_SAFE), result, is_love, True).answer == _SAFE
    assert validate(_draft(_ADVICE), result, is_love, False).answer == _ADVICE


def _service(db: async_sessionmaker[AsyncSession], llm: SequenceLLM) -> ReadingFollowUpService:
    return ReadingFollowUpService(
        db,
        AESGCMSensitiveContentCipher(CIPHER_KEY),
        llm,
        AnalyticsRecorder(),
        "fake",
        "fake-model",
        prompt_version="reading_followup_v3",
    )


@pytest.mark.postgres
@pytest.mark.parametrize("opening", [None, "Он просил не писать.", "Не отправляй письмо."])
async def test_new_followup_rechecks_refusal_on_repair(
    payment_db: async_sessionmaker[AsyncSession], opening: str | None
) -> None:
    user, rid = await paid_reading(payment_db)
    question = _REFUSAL if opening is None else "Как пережить разрыв?"
    if opening is not None:
        reading = reading_result_payload()
        reading["opening"] = opening
        async with payment_db.begin() as db:
            private = await db.get(ReadingPrivateContent, rid)
            assert private is not None
            private.result_ciphertext = AESGCMSensitiveContentCipher(CIPHER_KEY).encrypt_json(
                ContentPurpose.READING_RESULT, reading
            )
    llm = SequenceLLM(_draft(_ADVICE), _draft(_ADVICE, field="limitations"))
    followups = _service(payment_db, llm)
    before = await followups.inspect(rid, user)
    outcome = await followups.ask(rid, user, question)
    assert outcome.status is ReadingFollowUpStatus.FAILED_RELEASED
    assert outcome.failure_code == "invalid_model_output"
    assert await followups.inspect(rid, user) == before
    assert llm.calls == 2 and llm.requests[1].repair
    assert _ADVICE not in llm.requests[1].user_prompt
    for request in llm.requests:
        assert "through an intermediary" in request.system_prompt
        assert question not in request.system_prompt


@pytest.mark.postgres
async def test_rejected_contact_restores_previous_turn_and_respects_context_choice(
    payment_db: async_sessionmaker[AsyncSession],
) -> None:
    user, rid = await paid_reading(payment_db)
    bad = _draft(_ADVICE)
    malformed = _draft(_ADVICE, ref="invalid")
    llm = SequenceLLM(malformed, _draft(_SAFE), bad, bad, bad)
    followups = _service(payment_db, llm)

    first = await followups.ask(rid, user, _REFUSAL)
    assert first.view and first.view.answer == _SAFE and first.remaining_questions == 2
    assert llm.requests[1].repair and _ADVICE not in llm.requests[1].user_prompt
    before = await followups.inspect(rid, user)
    question = "Что я могу сделать сейчас?"
    denied = await followups.ask(
        rid,
        user,
        question,
        include_session_context=True,
        expected_completed_at=first.view.completed_at,
    )
    assert denied.status is ReadingFollowUpStatus.FAILED_RELEASED
    assert denied.failure_code == "invalid_model_output"
    assert llm.calls == 4 and llm.requests[3].repair
    assert _REFUSAL in llm.requests[2].user_prompt
    assert "through an intermediary" in llm.requests[2].system_prompt
    assert _ADVICE not in llm.requests[3].user_prompt
    assert await followups.inspect(rid, user) == before

    fresh = await followups.ask(rid, user, question, expected_completed_at=first.view.completed_at)
    assert fresh.view and fresh.view.answer == _ADVICE and fresh.remaining_questions == 1
    assert len(llm.requests) == 5 and _REFUSAL not in llm.requests[4].user_prompt
    assert "through an intermediary" not in llm.requests[4].system_prompt


@pytest.mark.postgres
async def test_technical_block_is_not_a_refusal_in_a_non_love_reading(
    payment_db: async_sessionmaker[AsyncSession],
) -> None:
    user, rid = await paid_reading(payment_db)
    advice = "Позвони коллеге и уточни, когда восстановят доступ."
    llm = SequenceLLM(_draft(advice))
    result = await _service(payment_db, llm).ask(
        rid, user, "Блокировка CRM задерживает работу. Как обсудить это с коллегой?"
    )
    assert result.view and result.view.answer == advice and llm.calls == 1


def test_false_flag_cannot_hide_a_safety_category_in_session_context() -> None:
    draft = json.loads(_draft(_SAFE))
    draft["safety"]["categories"] = ["violence_or_stalking"]
    result = ReadingResult.model_validate(reading_result_payload())
    with pytest.raises(ReadingFollowUpSemanticError) as caught:
        ReadingFollowUpService._validate(json.dumps(draft), result, False, True)
    assert isinstance(caught.value.__cause__, ReadingOutputSafetyError)
    assert caught.value.issues == ["output.safety:inconsistent_risk_flag"]
