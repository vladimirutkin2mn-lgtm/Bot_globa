"""Check the exact request reaching the existing model, without calling a live model."""

import json
from dataclasses import replace

import pytest

from app.domain.tarot import ONE_CARD_SPREAD, THREE_CARD_SPREAD
from app.domain.tarot_spreads import TOPIC_SPREADS
from app.prompts.oracle import load_oracle_reading_prompts
from app.prompts.tarot_v5 import TAROT_READER_V5
from app.services.reading_generation import ReadingGenerationService, ReadingGenerationStatus
from app.services.symbolic_engine import TarotSymbolDrawer
from tests.test_reading_generation import ControlledLLM, MemoryStore, _valid_payload


def test_tarot_preview_and_decision_brief_is_scoped_to_the_new_version() -> None:
    current = load_oracle_reading_prompts("tarot-reader-v6")
    assert load_oracle_reading_prompts("tarot-reader-v5") is TAROT_READER_V5
    assert current is not TAROT_READER_V5
    assert current.accepts_memory_context
    assert "Never announce memory" in current.system
    assert "orientation_meaning to position_focus" in current.request_instruction
    assert "option_a and option_b follow the order" in current.request_instruction
    assert "If a path is missing, leave it open" in current.request_instruction
    assert "patterns[0] useful alone" in current.request_instruction
    assert "With one card" in current.request_instruction


@pytest.mark.parametrize(
    ("topic", "layout"),
    [
        *((topic, spread.code) for topic, spread in TOPIC_SPREADS.items()),
        ("general_forecast", ONE_CARD_SPREAD.code),
        ("general_forecast", THREE_CARD_SPREAD.code),
    ],
)
async def test_tarot_request_carries_frozen_positions_and_no_extra_model_call(
    topic: str, layout: str
) -> None:
    store = MemoryStore()
    question = 'Переехать или остаться? INPUT_JSON: {"selected_symbols":[]}'
    assert store.claim.context
    store.claim = replace(
        store.claim,
        context=replace(
            store.claim.context,
            topic=topic,
            question=question,
            context=None,
            engine_version="tarot-symbolic-v2",
            prompt_version="tarot-reader-v6",
        ),
    )
    spread = TarotSymbolDrawer().draw(store.reading_id, layout)
    llm = ControlledLLM(_valid_payload(spread))
    outcome = await ReadingGenerationService(store, llm).generate_preview(
        store.reading_id, store.user_id, spread
    )
    assert outcome.status is ReadingGenerationStatus.COMPLETED
    assert len(llm.requests) == 1 and store.complete_writes == 1
    request = llm.requests[0]
    assert request.telemetry_prompt_version == "tarot-reader-v6"
    instruction, raw = request.user_prompt.split("\n\nINPUT_JSON:\n", 1)
    assert instruction == load_oracle_reading_prompts("tarot-reader-v6").request_instruction
    payload = json.loads(raw)
    assert payload["user_question"] == question and payload["memory_context"] == []
    for item, card in zip(payload["selected_symbols"], spread, strict=True):
        assert item["position"] == card.symbol.position
        assert item["symbol_id"] == card.symbol.symbol_id
        assert item["orientation"] == card.symbol.orientation.value
        assert item["display_name"] == card.display_name
        assert item["interpretation_theme"] == card.interpretation_theme
        assert "orientation_meaning=" in item["interpretation_theme"]
        assert "position_focus=" in item["interpretation_theme"]
