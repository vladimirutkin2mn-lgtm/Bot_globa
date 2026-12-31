"""Real renderers and generation boundaries, with no charge or provider calls."""

import json
from dataclasses import replace
from uuid import uuid4

import pytest

from app.bot.horoscope_renderer import HoroscopeRenderer
from app.bot.persona_flows import LOVE_ORACLE_FLOW, MYSTICAL_PSYCHOLOGIST_FLOW, TAROT_FLOW
from app.bot.reading_offer import SESSION_TERMS
from app.bot.reading_renderer import ReadingCopy, render_full, render_micro_preview, render_preview
from app.domain.conversion_experiment import FreePreviewVariant
from app.domain.horoscope import AstrologyReadingResult
from app.domain.reading_depth import reading_adds_detail
from app.domain.reading_generation import (
    ReadingGenerationClaim,
    ReadingGenerationClaimStatus,
    StoredReadingResult,
)
from app.domain.reading_result import ReadingScenario
from app.services.horoscope_generation import HoroscopeGenerationService, HoroscopeGenerationStatus
from app.services.horoscope_storage import serialize_horoscope
from app.services.reading_generation import ReadingGenerationService, ReadingGenerationStatus
from app.services.reading_offer import ReadingAction
from tests.horoscope_helpers import sample_fact_bundle, valid_horoscope_payload
from tests.test_free_preview_experiment import _outcome
from tests.test_horoscope_generation import RecordingFacts, RecordingStore, SequenceLLM, _claimed
from tests.test_preview_promises import _answer
from tests.test_reading_generation import ControlledLLM, MemoryStore, _symbols, _valid_payload

REPLY = "Можно ответить «Давай увидимся. Я готов поговорить, но пока не готов решать»."
OBSERVATION = "Она предложила встретиться на выходных."
CONDITION = "Если решение нужно уже на встрече, предложи перенести её."
STEP = "Спроси, подходит ли ей такой формат."
REPEATED = "Можно отложить встречу."
REPHRASED = "  МОЖНО   отложить встречу! "
REORDERED = "Встречу можно отложить."


@pytest.mark.parametrize(
    "shown,hidden",
    [
        (REPEATED, REORDERED),
        ("Можно, пожалуй, отложить встречу.", "Встречу, пожалуй, можно перенести."),
        ("Прояснить время встречи можно.", "Можно уточнить время встречи."),
        (REPEATED, "Встречу можно перенести."),
        ("Время встречи можно уточнить.", "Можно уточнить время встречи."),
        ("Стоит уточнить дату звонка.", "Дату звонка стоит уточнить."),
        ("Ответ стоит обсудить.", "Стоит обсудить ответ."),
        ("Можно сделать паузу.", "Можно паузу сделать."),
    ],
)
def test_reordered_advice_is_not_paid_detail_in_either_preview(shown: str, hidden: str) -> None:
    result = _answer().model_copy(
        update={
            "opening": REPLY,
            "practical_step": hidden,
            "possible_scenarios": [ReadingScenario(scenario=shown, conditions=[shown])],
        }
    )
    copy = LOVE_ORACLE_FLOW.copy
    outcome = _outcome(result, FreePreviewVariant.BASELINE)
    baseline = "\n".join(render_preview(outcome, copy))
    micro = "\n".join(render_micro_preview(outcome, copy))
    complete = "\n".join(render_preview(_outcome(result, FreePreviewVariant.COMPLETE), copy))
    for preview in (baseline, micro):
        assert "новых подробностей" in preview and shown in preview and hidden not in preview
    assert "новых подробностей" in complete and hidden in complete and shown not in complete
    full = "\n".join(render_full(outcome, copy))
    assert shown in full and hidden in full


@pytest.mark.parametrize(
    "shown,hidden",
    [
        ("Не он попросил её позвонить.", "Он не попросил её позвонить."),
        ("Ким ждёт Ли.", "Ли ждёт Ким."),
        ("Перенести с 2 на 3.", "Перенести с 3 на 2."),
        ("Если есть силы, можно работать.", "Если можно работать, есть силы."),
        ("Начать писать, потом читать.", "Начать читать, потом писать."),
        ("Лучше написать ответ.", "Написать ответ лучше."),
        (REPEATED, f"{REORDERED} {STEP}"),
        ("Можно отложить решение.", "Решение можно перенести."),
        ("Можно перенести встречу.", "Нельзя переносить встречу."),
        ("Можно перенести встречу.", "Можно перенести встречу на 2 часа."),
        ("Согласуй формат встречи.", CONDITION),
    ],
)
def test_order_can_change_meaning_and_new_sentences_still_count(shown: str, hidden: str) -> None:
    result = _answer().model_copy(
        update={
            "practical_step": shown,
            "possible_scenarios": [ReadingScenario(scenario=shown, conditions=[hidden])],
        }
    )
    for variant in (*FreePreviewVariant, None):
        assert reading_adds_detail(result, variant)


@pytest.mark.parametrize(
    "copy", [LOVE_ORACLE_FLOW.copy, TAROT_FLOW.copy, MYSTICAL_PSYCHOLOGIST_FLOW.copy]
)
def test_reply_precedes_observation_without_disclosing_paid_conditions(copy: ReadingCopy) -> None:
    result = _answer().model_copy(
        update={
            "opening": REPLY,
            "patterns": [OBSERVATION],
            "practical_step": STEP,
            "possible_scenarios": [
                ReadingScenario(
                    scenario="Разговор можно начать с ожиданий.", conditions=[CONDITION]
                )
            ],
        }
    )
    old = replace(_outcome(result, FreePreviewVariant.BASELINE), action=ReadingAction.USE_SESSION)
    baseline = "\n".join(render_preview(old, copy))
    complete = "\n".join(
        render_preview(replace(old, free_preview_variant=FreePreviewVariant.COMPLETE), copy)
    )
    micro = "\n".join(render_micro_preview(old, copy))
    for preview in (baseline, complete, micro):
        assert preview.count(REPLY) == 1 and CONDITION not in preview
        assert preview.count(SESSION_TERMS) == 1
    assert baseline.index(REPLY) < baseline.index(OBSERVATION)
    assert OBSERVATION not in micro and STEP not in micro and STEP not in baseline
    assert STEP in complete and CONDITION in "\n".join(render_full(old, copy))


@pytest.mark.parametrize(
    "note",
    [
        "Часовой — образ того, как может работать ожидание, а не диагноз.",
        "Образ двух внутренних голосов — способ понять паузу, а не диагноз.",
        "«Миротворец» — метафора возможной реакции, а не диагноз.",
    ],
)
def test_hidden_image_does_not_leave_an_orphaned_disclaimer(note: str) -> None:
    limit = "По одному сообщению нельзя судить о причине паузы."
    explanation = "Вторая роль помогает заметить привычку караулить ответ."
    result = _answer().model_copy(
        update={
            "opening": "Возможно, взгляд на экран ненадолго снимает тревогу.",
            "patterns": ["Тишина затягивается.", explanation],
            "uncertainty_note": f"{note} {limit}",
        }
    )
    copy = MYSTICAL_PSYCHOLOGIST_FLOW.copy
    for variant in FreePreviewVariant:
        outcome = _outcome(result, variant)
        text = "\n".join(render_preview(outcome, copy))
        assert note not in text and explanation not in text
        assert text.count(limit) == 1 and "диагноз" in text
        full = "\n".join(render_full(outcome, copy))
        assert explanation in full and f"{note} {limit}" in full


def _duplicate(scenario: str) -> str:
    raw = json.loads(_valid_payload())
    raw.update(
        symbols=[],
        opening=REPLY,
        patterns=[OBSERVATION],
        practical_step=REPEATED,
        possible_scenarios=[{"scenario": scenario, "conditions": [REPEATED]}],
    )
    return json.dumps(raw, ensure_ascii=False)


@pytest.mark.parametrize(
    "persona,version",
    [("love_oracle", "love-oracle-v4"), ("mystical_psychologist", "mystical-psychologist-v3")],
)
@pytest.mark.parametrize("scenario", [REPHRASED, REORDERED, "Встречу можно перенести."])
async def test_repair_replaces_repeated_step_without_disclosing_draft(
    persona: str, version: str, scenario: str
) -> None:
    store = MemoryStore()
    assert store.claim.context
    store.claim = replace(
        store.claim,
        context=replace(store.claim.context, persona_code=persona, prompt_version=version),
    )
    bad = _duplicate(scenario)
    good = json.loads(bad)
    good["possible_scenarios"] = [{"scenario": OBSERVATION, "conditions": [CONDITION]}]
    llm = ControlledLLM(bad, json.dumps(good))
    service = ReadingGenerationService(store, llm)
    outcome = await service.generate_preview(store.reading_id, store.user_id, ())
    assert outcome.status is ReadingGenerationStatus.COMPLETED and outcome.repair_used
    assert len(llm.requests) == 2 and llm.requests[-1].repair
    assert (
        "observable" in llm.requests[-1].user_prompt
        and REPEATED not in llm.requests[-1].user_prompt
        and scenario not in llm.requests[-1].user_prompt
    )
    assert store.complete_writes == 1 and store.result == good
    store.claim = ReadingGenerationClaim(
        ReadingGenerationClaimStatus.READY, ready=StoredReadingResult(json.loads(bad), ())
    )
    saved = await service.generate_preview(store.reading_id, store.user_id, ())
    assert saved.idempotent and saved.result and len(llm.requests) == 2
    old = _outcome(saved.result, FreePreviewVariant.COMPLETE)
    text = "\n".join(render_preview(old, LOVE_ORACLE_FLOW.copy))
    assert "новых подробностей" in text and "возможный сценарий и его условия" not in text
    assert REPLY in "\n".join(render_full(old, LOVE_ORACLE_FLOW.copy))


async def test_no_second_repair_even_for_a_single_previously_visible_card() -> None:
    store = MemoryStore()
    cards = _symbols()[:1]
    raw = json.loads(_valid_payload(cards))
    raw["symbols"][0]["interpretation"] = REPEATED
    raw["possible_scenarios"] = [{"scenario": REPEATED, "conditions": [REPHRASED]}]
    bad = json.dumps(raw)
    llm = ControlledLLM(bad, bad)
    result = await ReadingGenerationService(store, llm).generate_preview(
        store.reading_id, store.user_id, cards
    )
    assert result.status is ReadingGenerationStatus.FAILED
    assert len(llm.requests) == 2 and store.complete_writes == 0 and store.failure_writes == 1


@pytest.mark.parametrize("step", [REPEATED, REORDERED])
async def test_astrology_repair_keeps_the_same_facts_and_legacy_access(step: str) -> None:
    rid, uid = uuid4(), uuid4()
    bundle = sample_fact_bundle()
    store = RecordingStore(_claimed(rid, uid))
    facts = RecordingFacts(bundle)
    good = valid_horoscope_payload(bundle)
    bad = dict(
        good,
        practical_step=step,
        possible_scenarios=[{"scenario": REPEATED, "conditions": [REPHRASED]}],
    )
    result = AstrologyReadingResult.model_validate_json(json.dumps(bad))
    llm = SequenceLLM([bad, good])
    service = HoroscopeGenerationService(store, llm, facts)
    outcome = await service.generate_preview(rid, uid)
    assert outcome.status is HoroscopeGenerationStatus.COMPLETED and outcome.repair_used
    assert len(llm.requests) == 2 and len(facts.calls) == 1
    assert all(bundle.digest() in r.user_prompt for r in llm.requests)
    assert REPEATED not in llm.requests[-1].user_prompt and step not in llm.requests[-1].user_prompt
    store.claim = ReadingGenerationClaim(
        ReadingGenerationClaimStatus.READY,
        ready=StoredReadingResult(serialize_horoscope(result, bundle), ()),
    )
    replay = await service.generate_preview(rid, uid)
    assert replay.idempotent and replay.result == result and len(llm.requests) == 2
    assert len(facts.calls) == 1
    renderer = HoroscopeRenderer()
    assert step in renderer.render(result, bundle).text
    for preview in (renderer.render_preview, renderer.render_micro_preview):
        text = preview(result, bundle).text
        assert "новых подробностей" in text
        assert text.count(REPEATED) == 1


def test_legacy_warning_keeps_the_one_visible_scenario_and_original_full_text() -> None:
    result = _answer().model_copy(
        update={
            "opening": REPLY,
            "patterns": [REPLY.upper(), "Отдельное наблюдение остаётся в полном тексте."],
            "practical_step": REPEATED,
            "possible_scenarios": [ReadingScenario(scenario=REPEATED, conditions=[REPHRASED])],
        }
    )
    outcome = _outcome(result, FreePreviewVariant.BASELINE)
    for copy in (LOVE_ORACLE_FLOW.copy, MYSTICAL_PSYCHOLOGIST_FLOW.copy):
        for renderer in (render_preview, render_micro_preview):
            text = "\n".join(renderer(outcome, copy))
            assert text.count(REPEATED) == 1 and text.count(REPLY) == 1
            assert REPLY.upper() not in text and result.patterns[1] not in text
            assert text.index(REPEATED) < text.index("новых подробностей")
        assert result.patterns[1] in "\n".join(render_full(outcome, copy))


@pytest.mark.parametrize(
    "tail",
    [
        ": одного сообщения мало, чтобы понять, что случилось.",
        ", и по реакции нельзя судить о намерениях другого человека.",
        "; важно учитывать и другие объяснения.",
    ],
)
def test_image_disclaimer_does_not_erase_attached_caveats(tail: str) -> None:
    note = f"Часовой — образ ожидания, а не диагноз{tail}"
    result = _answer().model_copy(update={"uncertainty_note": note})
    for variant in FreePreviewVariant:
        shown = render_preview(_outcome(result, variant), MYSTICAL_PSYCHOLOGIST_FLOW.copy)
        assert note in "\n".join(shown)


@pytest.mark.parametrize(
    "step,scenario",
    [
        ("Ким ждёт Ли.", "Ли ждёт Ким."),
        ("Ким ждёт Ли.", "Ли ждет Ким."),
        ("Ира зовёт Сашу.", "Сашу зовёт Ира."),
        ("Коля любит Юлю.", "Юля любит Колю."),
        ("Нужно перенести встречу.", "Не нужно переносить встречу."),
        ("Можно отложить встречу.", "Нельзя откладывать встречу."),
        ("Юля ждёт Кима.", "Ким ждёт Юлю."),
        ("Маша зовет Ваню.", "Маша зовёт Ваню."),
        ("Нельзя переносить встречу.", "Можно перенести встречу."),
        ("Можно отложить встречу.", "Встречу нельзя отложить."),
        ("Нельзя переносить встречу.", "Встречу можно переносить."),
    ],
)
def test_reversal_alone_is_not_a_supported_promise(step: str, scenario: str) -> None:
    result = _answer().model_copy(
        update={
            "opening": REPLY,
            "practical_step": step,
            "possible_scenarios": [ReadingScenario(scenario=scenario, conditions=[scenario])],
        }
    )
    copy = LOVE_ORACLE_FLOW.copy
    base = _outcome(result, FreePreviewVariant.BASELINE)
    complete = _outcome(result, FreePreviewVariant.COMPLETE)
    for preview in (
        render_preview(base, copy),
        render_preview(complete, copy),
        render_micro_preview(base, copy),
    ):
        text = "\n".join(preview)
        assert REPLY in text
        assert "новых подробностей" in text
    full = "\n".join(render_full(base, copy))
    assert step in full and scenario in full


@pytest.mark.parametrize("condition", ["Согласуйте формат встречи.", CONDITION])
def test_one_repeated_condition_does_not_promise_extra_signs(condition: str) -> None:
    scenario = "Согласуйте формат встречи."
    result = _answer().model_copy(
        update={
            "opening": REPLY,
            "practical_step": CONDITION,
            "possible_scenarios": [ReadingScenario(scenario=scenario, conditions=[condition])],
        }
    )
    copy = LOVE_ORACLE_FLOW.copy
    base = _outcome(result, FreePreviewVariant.BASELINE)
    complete = _outcome(result, FreePreviewVariant.COMPLETE)
    for preview in (render_preview(base, copy), render_micro_preview(base, copy)):
        text = "\n".join(preview)
        assert REPLY in text and CONDITION not in text
        assert "практический шаг" in text and "признакам" not in text and "условия" not in text
    expanded = "\n".join(render_preview(complete, copy))
    assert CONDITION in expanded and "сценарий и его условия" not in expanded
    assert CONDITION in "\n".join(render_full(base, copy))
