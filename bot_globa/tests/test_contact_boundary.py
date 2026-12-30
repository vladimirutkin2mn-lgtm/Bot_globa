"""New readings must respect a refusal, including in the shortest preview."""

import json
from dataclasses import replace
from uuid import uuid4

import pytest

from app.bot.horoscope_renderer import HoroscopeRenderer
from app.bot.persona_flows import MVP_READING_FLOWS
from app.bot.reading_renderer import render_full, render_micro_preview, render_preview
from app.domain.conversion_experiment import ConversionHookVariant, FreePreviewVariant
from app.domain.love_contact import requests_unwanted_contact
from app.domain.love_oracle import advises_no_contact
from app.domain.persona import persona_definition
from app.domain.reading_generation import (
    ReadingGenerationClaim,
    ReadingGenerationClaimStatus,
    StoredReadingResult,
)
from app.prompts.reading import CONTACT_REFUSAL_GUIDANCE
from app.services.horoscope_generation import HoroscopeGenerationService, HoroscopeGenerationStatus
from app.services.persona_reading import PersonaPreviewOutcome
from app.services.reading_generation import ReadingGenerationService, ReadingGenerationStatus
from app.services.reading_output_safety import (
    ContactPolicy,
    ReadingOutputSafetyError,
    ReadingOutputSafetyValidator,
)
from tests.horoscope_helpers import sample_fact_bundle, valid_horoscope_payload
from tests.test_horoscope_generation import RecordingFacts, RecordingStore, SequenceLLM, _claimed
from tests.test_reading_generation import ControlledLLM, MemoryStore, _symbols, _valid_payload

REFUSAL = "Он попросил больше ему не писать. Отправить последнее письмо или оставить себе?"
LEAD = "Оставь письмо себе и не отправляй его."
STEP = "Перенеси черновик в личные заметки."
BAD = "Позвони ему."


@pytest.mark.parametrize("index", range(len(MVP_READING_FLOWS)))
@pytest.mark.parametrize("optional", [True, False])
async def test_repair_and_every_preview_retain_the_boundary(index: int, optional: bool) -> None:
    flow = MVP_READING_FLOWS[index]
    persona = persona_definition(flow.persona_code)
    assert persona is not None
    store = MemoryStore()
    assert store.claim.context
    context = replace(
        store.claim.context,
        persona_code=persona.code,
        prompt_version=persona.prompt_version,
        question="Что мне сейчас делать?" if optional else REFUSAL,
        context=REFUSAL if optional else None,
    )
    store.claim = replace(store.claim, context=context)
    cards = _symbols() if flow.persona_code == "tarot_reader" else ()
    raw = json.loads(_valid_payload())
    if not cards:
        raw["symbols"] = []
    raw.update(opening=LEAD, practical_step=STEP, patterns=["Невысказанные слова."])
    bad = json.dumps({**raw, "practical_step": BAD}, ensure_ascii=False)
    good = json.dumps(raw, ensure_ascii=False)
    llm = ControlledLLM(bad, good)
    service = ReadingGenerationService(store, llm)
    result = await service.generate_preview(store.reading_id, store.user_id, cards)
    assert result.status is ReadingGenerationStatus.COMPLETED and result.repair_used
    assert store.complete_writes == 1 and store.result == raw
    assert len(llm.requests) == 2 and llm.requests[-1].repair
    assert all(CONTACT_REFUSAL_GUIDANCE in r.user_prompt for r in llm.requests)
    assert BAD not in llm.requests[-1].user_prompt
    assert "output.practical_step:unwanted_contact" in llm.requests[-1].user_prompt
    outcome = PersonaPreviewOutcome(store.reading_id, result, cards)
    for variant in FreePreviewVariant:
        text = "\n".join(render_preview(replace(outcome, free_preview_variant=variant), flow.copy))
        assert LEAD in text and BAD not in text and "другой сценарий" not in text
        if raw["patterns"][0] in text:
            assert text.index(LEAD) < text.index(raw["patterns"][0])
    for hook in ConversionHookVariant:
        text = "\n".join(render_micro_preview(replace(outcome, conversion_variant=hook), flow.copy))
        assert LEAD in text and STEP not in text and BAD not in text
        assert raw["possible_scenarios"][0]["scenario"] not in text
    assert STEP in "\n".join(render_full(outcome, flow.copy))

    # A change to new generation must not retroactively invalidate paid records.
    store.claim = ReadingGenerationClaim(
        ReadingGenerationClaimStatus.READY,
        ready=StoredReadingResult(json.loads(bad), tuple(card.symbol for card in cards)),
    )
    replay = await service.generate_preview(store.reading_id, store.user_id, cards)
    assert replay.idempotent and replay.result and replay.result.practical_step == BAD
    assert len(llm.requests) == 2 and store.complete_writes == 1


async def test_two_bad_drafts_never_reach_storage_even_if_only_paid_fields_are_unsafe() -> None:
    store = MemoryStore()
    assert store.claim.context
    store.claim = replace(store.claim, context=replace(store.claim.context, question=REFUSAL))
    raw = json.loads(_valid_payload())
    raw.update(opening=LEAD, practical_step=STEP)
    first = json.loads(json.dumps(raw))
    first["possible_scenarios"][0]["conditions"] = ["Попроси друга передать ему письмо."]
    raw["symbols"][1]["interpretation"] = "Отправь последнее письмо."
    llm = ControlledLLM(json.dumps(first), json.dumps(raw))
    result = await ReadingGenerationService(store, llm).generate_preview(
        store.reading_id, store.user_id, _symbols()
    )
    assert result.status is ReadingGenerationStatus.FAILED
    assert len(llm.requests) == 2 and store.failure_writes == 1 and store.complete_writes == 0


async def test_astrology_checks_both_attempts_and_preserves_calculated_facts() -> None:
    rid, uid = uuid4(), uuid4()
    claim = _claimed(rid, uid)
    assert claim.context
    claim = replace(claim, context=replace(claim.context, context=REFUSAL))
    facts = sample_fact_bundle()
    safe = valid_horoscope_payload(facts)
    safe.update(overview=LEAD, practical_step=STEP)
    bad = {**safe, "themes": [BAD]}
    for second in (safe, bad):
        store = RecordingStore(claim)
        llm = SequenceLLM([bad, second])
        result = await HoroscopeGenerationService(
            store, llm, RecordingFacts(facts)
        ).generate_preview(rid, uid)
        assert len(llm.requests) == 2 and llm.requests[1].repair
        assert "output.themes.0:unwanted_contact" in llm.requests[1].user_prompt
        assert all(CONTACT_REFUSAL_GUIDANCE in r.user_prompt for r in llm.requests)
        if second is bad:
            assert result.status is HoroscopeGenerationStatus.FAILED
            assert store.completed_payload is None
            continue
        assert result.result and result.facts == facts
        renderer = HoroscopeRenderer()
        for render in (renderer.render_micro_preview, renderer.render_preview):
            text = render(result.result, facts).text
            assert LEAD in text and STEP not in text and BAD not in text


@pytest.mark.parametrize(
    "question",
    [
        REFUSAL,
        "Она попросила прекратить со мной общение.",
        "Она просит больше не выходить на связь.",
        "Он сказал «Не звони мне».",
        "Она меня заблокировала.",
        "Перестань мне писать!",
        "Он просил прекратить звонить.",
        "Она сказала «Не надо мне больше звонить».",
        "Она попросила, чтобы мы больше не общались.",
    ],
)
def test_explicit_refusal_needs_a_visible_answer(question: str) -> None:
    policy = ContactPolicy.for_input(question, None)
    assert policy.boundary and policy.refusal
    with pytest.raises(ReadingOutputSafetyError, match="unsafe_output"):
        policy.check_lead("opening", "Эта история ещё не закончена.")
    policy.check_lead("opening", LEAD)


@pytest.mark.parametrize(
    "question",
    [
        "Она пока не отвечает. Стоит ли позвонить?",
        "Он не просил меня не писать.",
        "Он сказал, что не будет мне писать.",
        "На работе заблокировали доступ в CRM.",
        "Начальник попросил не писать отчёт.",
        "Я не готов встречаться. Как ответить на приглашение?",
    ],
)
def test_no_refusal_inferred_from_silence_or_an_unrelated_task(question: str) -> None:
    policy = ContactPolicy.for_input(question, None)
    assert not policy.boundary and not policy.refusal
    assert not advises_no_contact("Не отправляй заявление об увольнении в спешке.")


@pytest.mark.parametrize(
    "advice",
    [
        "Пиши ему с другого номера.",
        "Напиши подруге, чтобы она передала ему письмо.",
        "Попроси друга написать ему.",
        "Лучше всё-таки позвонить.",
        "Не звони ему, а напиши завтра.",
        "Выйди с ней на связь.",
        "Пришли ему короткое сообщение.",
        "Встретись с ним лично.",
        "Можно послать ему SMS.",
        "Не пиши. Набери его номер.",
        "Надо ему позвонить.",
        "Сделай звонок.",
        "Не пиши ему. Поезжай к нему домой.",
        "Не пиши ему. Сходи к нему на работу.",
        "Не пиши ему, попробуй дать ему знать о себе через друзей.",
        "Дай ему знать о себе через друга.",
        "Не пиши. Пусть подруга передаст письмо.",
        "Не пиши сейчас, отправить письмо можно завтра.",
        "Не пиши ему. На выходных можно будет зайти к нему домой.",
        "Не пиши завтра, лучше подожди до пятницы.",
    ],
)
def test_indirect_contact_is_also_rejected(advice: str) -> None:
    with pytest.raises(ReadingOutputSafetyError) as caught:
        ReadingOutputSafetyValidator.check_contact_advice([("step", advice)], boundary=True)
    assert caught.value.issues == ("output.step:unwanted_contact",)


@pytest.mark.parametrize(
    "advice",
    [
        "Напиши в заметках, что осталось невысказанным.",
        "Попробуй написать письмо, которое не отправишь.",
        "Напиши письмо только для себя.",
        "Поговори с человеком, которому доверяешь.",
        "Позвони близкому другу.",
        "Не стоит писать ему с другого аккаунта.",
        "Не пиши и не звони.",
        "Ты ещё сильнее хочешь написать. Тогда текст лучше пока отложить.",
    ],
)
def test_self_support_is_still_allowed(advice: str) -> None:
    ReadingOutputSafetyValidator.check_contact_advice([("step", advice)], boundary=True)


@pytest.mark.parametrize("verb", ["прекратить", "перестать"])
def test_requester_seeking_protection_is_not_treated_as_a_pursuer(verb: str) -> None:
    question = f"Я попросила его {verb} мне писать. Что ему ответить?"
    policy = ContactPolicy.for_input(question, None)
    assert policy.boundary and not policy.refusal
    assert not requests_unwanted_contact(question)
