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


def _duplicate() -> str:
    raw = json.loads(_valid_payload())
    raw.update(
        symbols=[],
        opening=REPLY,
        patterns=[OBSERVATION],
        practical_step=REPEATED,
        possible_scenarios=[{"scenario": REPHRASED, "conditions": [REPEATED]}],
    )
    return json.dumps(raw, ensure_ascii=False)


@pytest.mark.parametrize(
    "persona,version",
    [("love_oracle", "love-oracle-v4"), ("mystical_psychologist", "mystical-psychologist-v3")],
)
async def test_repair_replaces_repeated_step_without_disclosing_draft(
    persona: str, version: str
) -> None:
    store = MemoryStore()
    assert store.claim.context
    store.claim = replace(
        store.claim,
        context=replace(store.claim.context, persona_code=persona, prompt_version=version),
    )
    good = json.loads(_duplicate())
    good["possible_scenarios"] = [{"scenario": OBSERVATION, "conditions": [CONDITION]}]
    llm = ControlledLLM(_duplicate(), json.dumps(good))
    service = ReadingGenerationService(store, llm)
    outcome = await service.generate_preview(store.reading_id, store.user_id, ())
    assert outcome.status is ReadingGenerationStatus.COMPLETED and outcome.repair_used
    assert len(llm.requests) == 2 and llm.requests[-1].repair
    assert (
        "observable" in llm.requests[-1].user_prompt
        and REPEATED not in llm.requests[-1].user_prompt
    )
    assert store.complete_writes == 1 and store.result == good
    store.claim = ReadingGenerationClaim(
        ReadingGenerationClaimStatus.READY, ready=StoredReadingResult(json.loads(_duplicate()), ())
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


async def test_astrology_repair_keeps_the_same_facts_and_legacy_access() -> None:
    rid, uid = uuid4(), uuid4()
    bundle = sample_fact_bundle()
    store = RecordingStore(_claimed(rid, uid))
    facts = RecordingFacts(bundle)
    good = valid_horoscope_payload(bundle)
    bad = dict(
        good,
        practical_step=REPEATED,
        possible_scenarios=[{"scenario": REPEATED, "conditions": [REPHRASED]}],
    )
    result = AstrologyReadingResult.model_validate_json(json.dumps(bad))
    llm = SequenceLLM([bad, good])
    service = HoroscopeGenerationService(store, llm, facts)
    outcome = await service.generate_preview(rid, uid)
    assert outcome.status is HoroscopeGenerationStatus.COMPLETED and outcome.repair_used
    assert len(llm.requests) == 2 and len(facts.calls) == 1
    assert all(bundle.digest() in r.user_prompt for r in llm.requests)
    assert REPEATED not in llm.requests[-1].user_prompt
    store.claim = ReadingGenerationClaim(
        ReadingGenerationClaimStatus.READY,
        ready=StoredReadingResult(serialize_horoscope(result, bundle), ()),
    )
    replay = await service.generate_preview(rid, uid)
    assert replay.idempotent and replay.result == result and len(llm.requests) == 2
    renderer = HoroscopeRenderer()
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
