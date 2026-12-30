"""Compare upgrade copy with the paid renderer for the very same saved answer."""

import json
from dataclasses import replace

import pytest

from app.bot.horoscope_renderer import HoroscopeRenderer
from app.bot.persona_flow import PersonaFlow
from app.bot.persona_flows import LOVE_ORACLE_FLOW, MYSTICAL_PSYCHOLOGIST_FLOW, TAROT_FLOW
from app.bot.reading_renderer import render_full, render_micro_preview, render_preview
from app.domain.conversion_experiment import ConversionHookVariant, FreePreviewVariant
from app.domain.horoscope import AstrologyReadingResult
from app.domain.reading_result import ReadingResult
from tests.horoscope_helpers import sample_fact_bundle, valid_horoscope_payload
from tests.test_conversion_hooks import _two_scenario_reading
from tests.test_free_preview_experiment import _outcome


def _answer(card_count: int = 0, scenarios: int = 1) -> ReadingResult:
    payload = _two_scenario_reading().model_dump()
    payload["symbols"] = payload["symbols"][:card_count]
    payload["patterns"] = []
    payload["reflection_questions"] = []
    payload["possible_scenarios"] = payload["possible_scenarios"][:scenarios]
    return ReadingResult.model_validate(payload)


def test_reflection_keeps_the_explanation_and_does_not_unlock_the_experiment() -> None:
    copy = MYSTICAL_PSYCHOLOGIST_FLOW.copy
    result = _answer(scenarios=2).model_copy(
        update={
            "opening": "Возможно, пауза усиливает тревогу.",
            "patterns": ["Вы снова проверяете сообщения."],
            "uncertainty_note": "Это <гипотеза> о вашей реакции.",
        }
    )
    outcome = replace(_outcome(result, FreePreviewVariant.COMPLETE), symbol_set_code=None)
    baseline = replace(outcome, free_preview_variant=FreePreviewVariant.BASELINE)
    micro = "\n".join(render_micro_preview(outcome, copy))
    complete = "\n".join(render_preview(outcome, copy))
    original = "\n".join(render_preview(baseline, copy))
    full = "\n".join(render_full(outcome, copy))
    assert result.patterns[0] not in micro and "Возможное объяснение" in micro
    assert result.patterns[0] in original and result.patterns[0] in full
    for text in (micro, original, complete, full):
        assert text.count(result.opening) == 1
    for text in (original, complete, full):
        assert text.count("&lt;гипотеза&gt;") == 1
    for text in (micro, original, complete):
        assert result.possible_scenarios[0].conditions[0] not in text
        assert result.possible_scenarios[1].scenario not in text
    assert result.practical_step not in micro and result.practical_step not in original
    assert result.practical_step in complete and result.practical_step in full


def test_reflection_does_not_repeat_a_limit_identical_to_its_opening() -> None:
    result = _answer()
    result = result.model_copy(update={"uncertainty_note": result.opening})
    outcome = replace(_outcome(result, FreePreviewVariant.COMPLETE), symbol_set_code=None)
    copy = MYSTICAL_PSYCHOLOGIST_FLOW.copy
    for renderer in (render_preview, render_micro_preview, render_full):
        assert "\n".join(renderer(outcome, copy)).count(result.opening) == 1


@pytest.mark.parametrize("flow", [LOVE_ORACLE_FLOW, MYSTICAL_PSYCHOLOGIST_FLOW])
def test_no_symbols_or_alternatives_promised_for_a_single_path(flow: PersonaFlow) -> None:
    result = _answer()
    outcome = replace(_outcome(result, FreePreviewVariant.COMPLETE), symbol_set_code=None)
    complete = "\n".join(render_preview(outcome, flow.copy))
    baseline = "\n".join(
        render_preview(
            replace(outcome, free_preview_variant=FreePreviewVariant.BASELINE), flow.copy
        )
    )
    full = "\n".join(render_full(outcome, flow.copy))
    scenario = result.possible_scenarios[0]
    assert "возможный сценарий и его условия" in complete
    assert scenario.scenario not in complete and result.practical_step in complete
    assert scenario.scenario in baseline and result.practical_step not in baseline
    assert baseline.count(result.opening) == 1
    assert scenario.conditions[0] in full and result.practical_step in full
    assert flow.copy.result_symbols_title not in full
    for preview in (baseline, complete):
        assert scenario.conditions[0] not in preview
        for absent in ("остальных", "альтернатив", "развилка", "притяжение", "точка разрыва"):
            assert absent not in preview.lower()


@pytest.mark.parametrize("variant", list(ConversionHookVariant))
def test_single_path_micro_never_promises_a_fork(variant: ConversionHookVariant) -> None:
    result = _answer()
    outcome = _outcome(result, FreePreviewVariant.COMPLETE, hook_variant=variant)
    micro = "\n".join(render_micro_preview(outcome, TAROT_FLOW.copy))
    assert "развилка" not in micro and "из линий" not in micro
    assert result.possible_scenarios[0].scenario in micro
    assert result.possible_scenarios[0].conditions[0] not in micro
    assert result.practical_step not in micro


@pytest.mark.parametrize("cards", [1, 2, 3])
@pytest.mark.parametrize("paths", [1, 2])
def test_remaining_cards_and_paths_depend_on_saved_result(cards: int, paths: int) -> None:
    result = _answer(cards, paths)
    outcome = _outcome(result, FreePreviewVariant.COMPLETE)
    preview = "\n".join(render_preview(outcome, TAROT_FLOW.copy))
    baseline = "\n".join(
        render_preview(
            replace(outcome, free_preview_variant=FreePreviewVariant.BASELINE), TAROT_FLOW.copy
        )
    )
    full = "\n".join(render_full(outcome, TAROT_FLOW.copy))
    assert ("второй карты" in preview) == (cards == 2)
    assert ("остальных карт" in preview) == (cards > 2)
    assert ("условия для каждого" in preview) == (paths > 1)
    assert ("другой сценарий" in baseline) == (paths > 1)
    assert "скрытый обмен" not in baseline
    assert result.symbols[0].interpretation in preview
    for card in result.symbols[1:]:
        assert card.interpretation not in preview and card.interpretation in full
    for scenario in result.possible_scenarios:
        assert scenario.scenario not in preview and scenario.scenario in full
        assert scenario.conditions[0] not in baseline and scenario.conditions[0] in full


@pytest.mark.parametrize("count", [1, 2, 3])
def test_astrology_only_offers_unseen_interpretations(count: int) -> None:
    facts = sample_fact_bundle()
    payload = valid_horoscope_payload(facts)
    payload["interpretations"] = [
        {"fact_ids": [fact.fact_id], "text": f"Interpretation number {index}."}
        for index, fact in enumerate(facts.facts[:count])
    ]
    payload["reflection_questions"] = []
    result = AstrologyReadingResult.model_validate_json(json.dumps(payload))
    renderer = HoroscopeRenderer()
    full = renderer.render(result, facts).text
    for preview, visible in (
        (renderer.render_preview(result, facts).text, 2),
        (renderer.render_micro_preview(result, facts).text, 1),
    ):
        assert ("ещё одно толкование" in preview) == (count == visible + 1)
        assert ("остальные толкования" in preview) == (count > visible + 1)
        assert "другой сценарий" not in preview
        assert "дополнительные расчётные опоры" not in preview
        assert result.possible_scenarios[0].conditions[0] not in preview
        assert result.practical_step not in preview and result.practical_step in full
        for i, item in enumerate(result.interpretations):
            assert item.text in full and (item.text in preview) == (i < visible)
