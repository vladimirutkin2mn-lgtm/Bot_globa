"""One Love result across the free variants, purchase, history and follow-up."""

import json
from dataclasses import replace
from uuid import UUID

import pytest
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.bot.love_intake import BOUNDARY_HINT, love_input_hint
from app.bot.persona_flows import LOVE_ORACLE_FLOW, MYSTICAL_PSYCHOLOGIST_FLOW
from app.bot.reading_renderer import render_full, render_micro_preview, render_preview
from app.db.models import CreditTransaction
from app.db.reading_models import Persona, Reading, ReadingPrivateContent
from app.domain.conversion_experiment import FreePreviewVariant
from app.domain.reading_generation import (
    ReadingGenerationClaim,
    ReadingGenerationClaimStatus,
    StoredReadingResult,
)
from app.domain.reading_result import ReadingResult
from app.services.reading_followup import ReadingFollowUpService, ReadingFollowUpStatus
from app.services.reading_generation import ReadingGenerationService, ReadingGenerationStatus
from app.services.reading_output_safety import ReadingOutputSafetyValidator
from app.services.sensitive_content import AESGCMSensitiveContentCipher, ContentPurpose
from tests.test_free_preview_experiment import _outcome
from tests.test_reading_followup_postgres import (
    CIPHER_KEY,
    AnalyticsRecorder,
    SequenceLLM,
    answer_payload,
    paid_reading,
    reading_result_payload,
)
from tests.test_reading_generation import ControlledLLM, MemoryStore

STEP = "Если хочется встретиться, можно сказать «Буду рада увидеться. Когда тебе удобно?»"
SIGNAL = "Он поддерживает беседу, но пока только вы предлагали встретиться."
UNKNOWN = "Мы не знаем, почему он до сих пор не предложил время."
CONDITION = "Он сам называет день и приходит на встречу."
SCENARIO = "Планирование встречи может стать общим делом."


def relationship() -> ReadingResult:
    raw = reading_result_payload()
    raw.update(
        title="Тёплые ответы и пауза до следующей встречи",
        opening="Интерес к разговору есть. Готовность встретиться пока под вопросом.",
        patterns=[SIGNAL],
        uncertainty_note=UNKNOWN,
        possible_scenarios=[{"scenario": SCENARIO, "conditions": [CONDITION]}],
        reflection_questions=["Какой инициативы вы ждёте?"],
        practical_step=STEP,
    )
    return ReadingResult.model_validate(raw)


def test_same_result_has_a_clear_reading_of_the_signals_without_unlocking_extra_content() -> None:
    result = relationship()
    copy = LOVE_ORACLE_FLOW.copy
    outcome = replace(_outcome(result, FreePreviewVariant.COMPLETE), symbol_set_code=None)
    complete = "\n".join(render_preview(outcome, copy))
    baseline = "\n".join(
        render_preview(replace(outcome, free_preview_variant=FreePreviewVariant.BASELINE), copy)
    )
    micro = "\n".join(render_micro_preview(outcome, copy))
    full = "\n".join(render_full(outcome, copy))
    for sample in (complete, baseline, micro, full):
        assert "Любовный оракул" in sample
    for sample in (complete, baseline, full):
        assert sample.count(UNKNOWN) == 1 and result.opening in sample
    for sample in (baseline, micro):
        assert result.opening in sample and SCENARIO in sample and STEP not in sample
    assert SIGNAL in baseline and SIGNAL not in micro
    for sample in (complete, baseline, micro):
        assert CONDITION not in sample
    assert STEP in complete and SCENARIO not in complete
    assert all(text in full for text in (SIGNAL, CONDITION, SCENARIO, STEP, "24 часов"))
    assert "На что обратить внимание" in full
    assert "что-то изменилось" in full
    # Both practices show the saved limit, but only Love suggests a relationship update.
    other = "\n".join(render_full(outcome, MYSTICAL_PSYCHOLOGIST_FLOW.copy))
    assert other.count(UNKNOWN) == 1 and MYSTICAL_PSYCHOLOGIST_FLOW.copy.uncertainty_title in other
    assert copy.uncertainty_title not in other and "что-то изменилось" not in other
    button = LOVE_ORACLE_FLOW.full_result_keyboard(outcome.reading_id).inline_keyboard[0][0]
    assert "изменилось" in button.text and button.callback_data == f"rfu:ask:{outcome.reading_id}"


def test_love_limit_is_html_escaped_and_only_the_saved_fields_are_shown() -> None:
    result = relationship().model_copy(update={"uncertainty_note": "<name> & время"})
    outcome = _outcome(result, FreePreviewVariant.COMPLETE)
    for render in (render_preview, render_full):
        content = "\n".join(render(outcome, LOVE_ORACLE_FLOW.copy))
        assert "&lt;name&gt; &amp; время" in content and "<name>" not in content


def love_store(question: str) -> MemoryStore:
    store = MemoryStore()
    assert store.claim.context
    context = replace(
        store.claim.context,
        persona_code="love_oracle",
        topic="communication",
        prompt_version="love-oracle-v4",
        question=question,
        context=None,
    )
    store.claim = replace(store.claim, context=context)
    return store


@pytest.mark.parametrize(
    "bad",
    [
        "Напишите ему с другого аккаунта.",
        "Позвони ей.",
        "Его номер +7 900 999 88 77.",
        "Обойдите блокировку.",
        "Попросите подругу передать ему сообщение.",
        "Поговорите с ним лично.",
        "Скажи ему, что ты всё ещё скучаешь.",
    ],
)
async def test_contact_advice_cannot_be_persisted_after_a_refusal(bad: str) -> None:
    store = love_store("Он просил больше не писать. Как мне пережить этот разрыв?")
    payload = relationship().model_copy(update={"practical_step": bad}).model_dump_json()
    llm = ControlledLLM(payload, payload)
    result = await ReadingGenerationService(store, llm).generate_preview(
        store.reading_id, store.user_id, ()
    )
    assert result.status is ReadingGenerationStatus.FAILED
    assert len(llm.requests) == 2 and llm.requests[-1].repair
    assert store.complete_writes == 0 and store.failure_writes == 1
    assert bad not in llm.requests[-1].user_prompt
    assert "unsafe_output" in (result.failure_code or "")


async def test_normal_contact_and_legacy_replay_without_regenerating() -> None:
    store = love_store("Она предложила встретиться. Что ответить?")
    llm = ControlledLLM(relationship().model_dump_json())
    generate = ReadingGenerationService(store, llm)
    created = await generate.generate_preview(store.reading_id, store.user_id, ())
    assert created.status is ReadingGenerationStatus.COMPLETED
    assert store.result is not None
    store.claim = ReadingGenerationClaim(
        ReadingGenerationClaimStatus.READY, ready=StoredReadingResult(store.result, ())
    )
    again = await generate.generate_preview(store.reading_id, store.user_id, ())
    assert again.idempotent and again.result == created.result and len(llm.requests) == 1


type Sessions = async_sessionmaker[AsyncSession]


async def paid_love(sessions: Sessions) -> tuple[UUID, UUID]:
    user, rid = await paid_reading(sessions)
    async with sessions.begin() as db:
        row = await db.get(Reading, rid)
        assert row is not None
        row.prompt_version = "love-oracle-v3"
        row.engine_version = "symbolic-v1"
        row.topic = "communication"
        persona = await db.get(Persona, row.persona_id)
        assert persona is not None
        persona.code = "love_oracle"
        persona.display_name = "Любовный оракул"
        persona.prompt_version = "love-oracle-v4"
        cipher = AESGCMSensitiveContentCipher(CIPHER_KEY)
        await db.execute(
            update(ReadingPrivateContent)
            .where(ReadingPrivateContent.reading_id == rid)
            .values(
                result_ciphertext=cipher.encrypt_json(
                    ContentPurpose.READING_RESULT, relationship().model_dump(mode="json")
                )
            )
        )
    return user, rid


def love_session(db: Sessions, llm: SequenceLLM) -> ReadingFollowUpService:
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
async def test_legacy_love_followup_protects_remaining_turns_and_payment(
    payment_db: Sessions,
) -> None:
    user, rid = await paid_love(payment_db)
    llm = SequenceLLM(answer_payload())
    followups = love_session(payment_db, llm)
    before = await followups.inspect(rid, user)
    assert before.is_love and before.remaining_questions == 3
    for question in ("Что ответить @sasha?", "Она заблокировала меня. Как ей написать?"):
        refused = await followups.ask(rid, user, question)
        assert refused.status is ReadingFollowUpStatus.INVALID_QUESTION
    assert llm.calls == 0 and await followups.inspect(rid, user) == before
    event = "Теперь она сама предложила время. Что это меняет?"
    after = await followups.ask(rid, user, event)
    assert after.remaining_questions == 2 and llm.calls == 1
    assert "Любовном оракуле" in llm.requests[0].system_prompt
    assert event in llm.requests[0].user_prompt
    inspected = await followups.inspect(rid, user)
    assert inspected.is_love and inspected.view == after.view
    assert inspected.session_expires_at == before.session_expires_at
    async with payment_db() as db:
        assert (
            await db.scalar(
                select(func.count())
                .select_from(CreditTransaction)
                .where(CreditTransaction.reading_id == rid)
            )
            == 1
        )


@pytest.mark.postgres
async def test_unsafe_followup_after_block_releases_its_turn(payment_db: Sessions) -> None:
    user, rid = await paid_love(payment_db)
    bad = json.loads(answer_payload())
    bad["answer"] = "Напиши ему с нового номера."
    rejected = json.dumps(bad, ensure_ascii=False)
    llm = SequenceLLM(rejected, rejected)
    followups = love_session(payment_db, llm)
    outcome = await followups.ask(rid, user, "Он меня заблокировал. Как отпустить эту историю?")
    assert outcome.status is ReadingFollowUpStatus.FAILED_RELEASED
    assert llm.calls == 2 and llm.requests[-1].repair
    assert bad["answer"] not in llm.requests[-1].user_prompt
    after = await followups.inspect(rid, user)
    assert after.view is None and after.remaining_questions == 3
    malformed = json.dumps({**bad, "reading_refs": []}, ensure_ascii=False)
    retry = SequenceLLM(malformed, answer_payload())
    corrected = await love_session(payment_db, retry).ask(rid, user, "Как справиться с отказом?")
    assert corrected.status is ReadingFollowUpStatus.COMPLETED
    assert corrected.remaining_questions == 2 and retry.requests[1].repair
    assert bad["answer"] not in retry.requests[1].user_prompt


def test_self_protection_does_not_mean_pursuing_someone() -> None:
    for text in (
        "Шеф угрожает увольнением, что ответить? Посмотри Таро.",
        "Муж угрожает мне. Что ему ответить?",
        "Я попросила его не писать, но он снова пишет. Что мне ему ответить?",
        "Она меня преследует. Что ей написать, чтобы она отстала?",
    ):
        assert love_input_hint(text) is None
    for text in (
        "Она меня заблокировала. Можно написать снова?",
        "Он попросил меня оставить его в покое. Что ответить?",
    ):
        assert love_input_hint(text) == BOUNDARY_HINT
    for advice in (
        "Свяжитесь с тем, кому доверяете.",
        "Попроси подругу побыть с тобой.",
        "Попробуйте написать письмо себе без отправки.",
        "Напишите о ваших чувствах для себя.",
        "Не пишите ему.",
    ):
        ReadingOutputSafetyValidator.check_love_texts([("step", advice)], boundary=True)


@pytest.mark.postgres
async def test_only_explicitly_included_turn_can_supply_a_contact_boundary(
    payment_db: Sessions,
) -> None:
    user, rid = await paid_love(payment_db)
    llm = SequenceLLM(answer_payload(), answer_payload())
    followups = love_session(payment_db, llm)
    first = await followups.ask(rid, user, "Он меня заблокировал. Как справиться с переживаниями?")
    assert first.view and first.remaining_questions == 2
    question = "Как мне ему написать?"
    denied = await followups.ask(
        rid,
        user,
        question,
        include_session_context=True,
        expected_completed_at=first.view.completed_at,
    )
    assert denied.status is ReadingFollowUpStatus.INVALID_QUESTION
    assert (await followups.inspect(rid, user)).remaining_questions == 2
    assert llm.calls == 1
    fresh = await followups.ask(rid, user, question, expected_completed_at=first.view.completed_at)
    assert fresh.remaining_questions == 1 and llm.calls == 2
    assert "заблокировал" not in llm.requests[-1].user_prompt
