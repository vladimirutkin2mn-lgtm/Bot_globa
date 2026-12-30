"""Telegram presentation coverage shared by every persona reading flow."""

from dataclasses import replace
from unittest.mock import AsyncMock, patch
from uuid import uuid4
from xml.etree import ElementTree

import pytest

from app.bot import persona_handlers
from app.bot.keyboards import main_menu_keyboard, more_menu_keyboard
from app.bot.persona_flow import PersonaFlow
from app.bot.persona_flows import (
    LOVE_ORACLE_FLOW,
    MVP_READING_FLOWS,
    MYSTICAL_PSYCHOLOGIST_FLOW,
    TAROT_FLOW,
)
from app.bot.reading_renderer import (
    TARGET_CHUNK,
    TELEGRAM_LIMIT,
    chunk_sections,
    render_full,
    render_micro_preview,
    render_preview,
)
from app.bot.reading_story_context import target_story_keyboard
from app.bot.scene_media import Scene
from app.bot.typography import quote
from app.domain.reading_result import (
    ReadingResult,
    ReadingSafetyAssessment,
    ReadingScenario,
    ReadingSymbolResult,
    ShareCardPayload,
)
from app.services.persona_reading import PersonaPreviewOutcome
from app.services.preview_entitlement import ReadingPreviewVisibility
from app.services.reading_generation import (
    ReadingGenerationResult,
    ReadingGenerationStatus,
)
from app.services.symbolic_engine import TarotSymbolDrawer

PRIVATE_MARKER = "private-question-must-not-leak"
SCENARIO = "A pause makes trade-offs clearer."
SCENARIO_CONDITION = "Write down the reversible parts."


def _outcome(
    *, with_symbols: bool, long: bool = False, patterns: list[str] | None = None
) -> PersonaPreviewOutcome:
    reading_id = uuid4()
    # Rendering does not choose a layout, so the fixture pins one explicitly rather than
    # relying on a default the drawer deliberately no longer has.
    drawer = TarotSymbolDrawer(spread_code="relationship_five_v1")
    contexts = drawer.draw(reading_id) if with_symbols else ()
    opening = "A" * 1900 if long else "A bounded reflective explanation."
    pattern = "B" * 1900 if long else "Separate urgency from importance."
    result = ReadingResult(
        title="A reflective spread",
        opening=opening,
        symbols=[
            ReadingSymbolResult(
                symbol_id=context.symbol.symbol_id,
                position=context.symbol.position,
                orientation=context.symbol.orientation,
                interpretation="A bounded interpretation.",
            )
            for context in contexts
        ],
        patterns=patterns if patterns is not None else [pattern],
        possible_scenarios=[
            ReadingScenario(
                scenario=SCENARIO,
                conditions=[SCENARIO_CONDITION],
            )
        ],
        reflection_questions=["Which value needs protection?"],
        practical_step="A bounded practical step.",
        uncertainty_note="The spread cannot determine external events.",
        share_card=ShareCardPayload(
            headline="A reflective spread",
            short_text="Pause before choosing.",
        ),
        safety=ReadingSafetyAssessment(high_risk_detected=False, categories=[]),
    )
    return PersonaPreviewOutcome(
        reading_id=reading_id,
        generation=ReadingGenerationResult(ReadingGenerationStatus.COMPLETED, result=result),
        symbols=contexts,
        symbol_set_code=drawer.set_code if with_symbols else None,
    )


def test_preview_exposes_complete_free_value_without_private_input() -> None:
    chunks = render_preview(_outcome(with_symbols=True), TAROT_FLOW.copy)
    text = "\n".join(chunks)

    assert "Быстрый взгляд" in text
    assert "Что видно" in text
    assert "Что между вами сейчас" in text
    assert "A bounded interpretation." in text
    assert "A bounded practical step." in text
    assert SCENARIO not in text
    assert SCENARIO_CONDITION not in text
    assert "Which value needs protection?" not in text
    assert "развлекательная практика" not in text
    assert PRIVATE_MARKER not in text
    assert all(0 < len(chunk) <= TELEGRAM_LIMIT for chunk in chunks)


def test_preview_omits_the_symbol_section_for_a_symbol_free_persona() -> None:
    chunks = render_preview(_outcome(with_symbols=False), LOVE_ORACLE_FLOW.copy)
    text = "\n".join(chunks)

    assert LOVE_ORACLE_FLOW.copy.drawn_symbols_title not in text
    assert "Образ" not in text
    assert SCENARIO not in text
    assert SCENARIO_CONDITION not in text
    assert "A bounded practical step." in text
    assert "развлекательная практика" not in text


def test_full_render_names_drawn_symbols_and_stays_within_the_limit() -> None:
    outcome = _outcome(with_symbols=True)
    chunks = render_full(outcome, TAROT_FLOW.copy)
    text = "\n".join(chunks)

    assert "Полный расклад" in text
    assert TAROT_FLOW.copy.result_symbols_title in text
    for context in outcome.symbols:
        assert context.display_name in text
    assert all(len(chunk) <= TELEGRAM_LIMIT for chunk in chunks)


def test_micro_preview_gives_one_signal_without_the_paid_sections() -> None:
    outcome = _outcome(with_symbols=True)

    chunks = render_micro_preview(outcome, TAROT_FLOW.copy)
    text = "\n".join(chunks)

    assert "Быстрый взгляд" in text
    assert "A bounded reflective explanation." in text
    assert "Separate urgency from importance." not in text
    assert "развлекательная практика" not in text
    # One validated scenario creates the open loop; its conditions and action stay paid.
    assert SCENARIO in text
    assert SCENARIO_CONDITION not in text
    assert TAROT_FLOW.copy.practical_step_title not in text
    assert "Which value needs protection?" not in text
    assert PRIVATE_MARKER not in text
    assert all(0 < len(chunk) <= TELEGRAM_LIMIT for chunk in chunks)


def test_micro_preview_still_names_the_symbols_that_were_already_fixed() -> None:
    outcome = _outcome(with_symbols=True)

    text = "\n".join(render_micro_preview(outcome, TAROT_FLOW.copy))

    for context in outcome.symbols:
        assert context.display_name in text


def test_micro_preview_is_shorter_than_the_first_free_preview() -> None:
    outcome = _outcome(with_symbols=True)

    micro = "\n".join(render_micro_preview(outcome, TAROT_FLOW.copy))
    preview = "\n".join(render_preview(outcome, TAROT_FLOW.copy))

    assert len(micro) < len(preview)


def test_renderer_keeps_large_valid_preview_below_telegram_limit() -> None:
    chunks = render_preview(_outcome(with_symbols=True, long=True), TAROT_FLOW.copy)

    assert chunks
    assert all(len(chunk) <= TELEGRAM_LIMIT for chunk in chunks)


@pytest.mark.parametrize("from_story", [False, True])
async def test_long_paid_result_delivers_all_patterns_then_one_keyboard(from_story: bool) -> None:
    patterns = [str(i) + "а" * 1389 for i in range(3)]
    outcome = replace(
        _outcome(with_symbols=False, patterns=patterns), visibility=ReadingPreviewVisibility.FULL
    )
    chunks = render_full(outcome, LOVE_ORACLE_FLOW.copy)
    assert all(0 < len(chunk) <= TARGET_CHUNK for chunk in chunks)
    assert all(sum(chunk.count(f"• {pattern}") for chunk in chunks) == 1 for pattern in patterns)
    assert "A bounded practical step." in chunks[-1]

    message = AsyncMock()
    bundle = AsyncMock()
    bundle.memory.should_offer_consent.return_value = False
    story_id = uuid4() if from_story else None
    markup = target_story_keyboard(
        LOVE_ORACLE_FLOW.full_result_keyboard(outcome.reading_id), story_id, outcome.reading_id
    )
    handlers = persona_handlers.PersonaReadingHandlers(LOVE_ORACLE_FLOW)
    with (
        patch.object(persona_handlers, "answer_scene", AsyncMock()) as first,
        patch.object(persona_handlers, "forget_screen", AsyncMock()),
    ):
        await handlers._deliver(
            message, AsyncMock(), outcome, bundle, uuid4(), continuation_story_id=story_id
        )
    first.assert_awaited_once_with(message, Scene.FULL_READING, chunks[0], reply_markup=None)
    calls = message.answer.await_args_list
    assert [call.args[0] for call in calls] == list(chunks[1:])
    assert [call.kwargs["reply_markup"] for call in calls] == [None] * (len(chunks) - 2) + [markup]


def test_oversized_section_preserves_formatting_escapes_and_emoji() -> None:
    text = "я" * (TARGET_CHUNK - 17) + "👩🏽‍💻" + "<&>🔮" * 800
    chunks = chunk_sections((f"<b><i>{quote(text)}</i></b>",))
    assert all(0 < len(chunk.encode("utf-16-le")) // 2 <= TARGET_CHUNK for chunk in chunks)
    assert all(chunk.startswith("<b><i>") and chunk.endswith("</i></b>") for chunk in chunks)
    assert any("👩🏽‍💻" in chunk for chunk in chunks)
    assert "".join("".join(ElementTree.fromstring(chunk).itertext()) for chunk in chunks) == text


@pytest.mark.parametrize("flow", MVP_READING_FLOWS, ids=lambda flow: flow.persona_code)
def test_callbacks_carry_only_codes_or_reading_id_within_the_telegram_limit(
    flow: PersonaFlow,
) -> None:
    reading_id = uuid4()
    keyboards = (
        flow.topics_keyboard(),
        flow.context_keyboard(),
        flow.handoff_keyboard(),
        flow.result_keyboard(reading_id, 2),
        flow.retry_keyboard(reading_id),
        flow.history_keyboard(((reading_id, "Выбор · 05.08.2026"),), page=1, has_next=True),
    )
    callbacks = [
        button.callback_data or ""
        for keyboard in keyboards
        for row in keyboard.inline_keyboard
        for button in row
    ]

    assert callbacks
    assert all(PRIVATE_MARKER not in callback for callback in callbacks)
    assert all(len(callback.encode()) <= 64 for callback in callbacks)
    assert flow.callback("retry", str(reading_id)) in callbacks
    assert flow.callback("offer", str(reading_id)) in callbacks
    assert flow.callback("history", "open", str(reading_id)) in callbacks
    assert flow.callback("history", "page", "0") in callbacks
    assert flow.callback("history", "page", "2") in callbacks


def test_every_flow_keeps_a_unique_namespace_while_cjm_exposes_core_practices() -> None:
    callbacks = {
        button.callback_data
        for keyboard in (main_menu_keyboard(), more_menu_keyboard())
        for row in keyboard.inline_keyboard
        for button in row
    }
    namespaces = [flow.namespace for flow in MVP_READING_FLOWS]

    assert len(set(namespaces)) == len(namespaces)
    assert {"oracle:tarot", "oracle:love", "menu:psy"} <= callbacks
    assert MYSTICAL_PSYCHOLOGIST_FLOW in MVP_READING_FLOWS


def test_each_flow_uses_its_own_state_group() -> None:
    groups = {flow.states for flow in MVP_READING_FLOWS}

    assert len(groups) == len(MVP_READING_FLOWS)
    assert TAROT_FLOW.states is not MYSTICAL_PSYCHOLOGIST_FLOW.states
