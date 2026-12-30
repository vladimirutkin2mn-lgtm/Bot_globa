"""Card numbers, their meaning and the paid contract survive unordered model JSON."""

import json
from dataclasses import replace
from uuid import UUID

import pytest
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.bot.persona_flows import TAROT_FLOW
from app.bot.reading_renderer import (
    orientation_label,
    render_full,
    render_micro_preview,
    render_preview,
    render_reveal,
)
from app.bot.tarot_copy import POSITION_TITLES, SPREAD_TITLES
from app.db.reading_models import Reading, ReadingPrivateContent, ReadingSymbol
from app.domain.conversion_experiment import FreePreviewVariant
from app.domain.reading import SymbolOrientation
from app.domain.reading_generation import (
    ReadingGenerationClaim,
    ReadingGenerationClaimStatus,
    StoredReadingResult,
)
from app.domain.reading_result import ReadingResult
from app.domain.tarot import ONE_CARD_SPREAD, THREE_CARD_SPREAD, TarotSpread
from app.domain.tarot_spreads import TOPIC_SPREADS
from app.prompts.reading_followup import tarot_numbering_guidance
from app.services.persona_reading import PersonaPreviewOutcome
from app.services.reading_followup import ReadingFollowUpService, ReadingFollowUpStatus
from app.services.reading_generation import ReadingGenerationService
from app.services.reading_result_validator import InvalidReadingResultError, ReadingResultValidator
from app.services.sensitive_content import AESGCMSensitiveContentCipher, ContentPurpose
from app.services.symbolic_engine import TarotSymbolDrawer
from tests.test_reading_followup_postgres import (
    CIPHER_KEY,
    AnalyticsRecorder,
    SequenceLLM,
    answer_payload,
    paid_reading,
)
from tests.test_reading_generation import ControlledLLM, MemoryStore, _valid_payload

LAYOUTS = (*TOPIC_SPREADS.values(), ONE_CARD_SPREAD, THREE_CARD_SPREAD)
FIXED_ID = UUID("11111111-2222-3333-4444-555555555555")


@pytest.mark.parametrize("layout", LAYOUTS, ids=[item.code for item in LAYOUTS])
async def test_reveal_and_replay_keep_role_card_and_interpretation_together(
    layout: TarotSpread,
) -> None:
    store = MemoryStore()
    draw = TarotSymbolDrawer().draw(store.reading_id, layout.code)
    expected = tuple(item.symbol for item in draw)
    shuffled = json.loads(_valid_payload(draw))
    for number, item in enumerate(shuffled["symbols"], 1):
        item["interpretation"] = f"Трактовка номер {number}."
    shuffled["symbols"].reverse()
    llm = ControlledLLM(json.dumps(shuffled))
    service = ReadingGenerationService(store, llm)
    generated = await service.generate_preview(store.reading_id, store.user_id, draw)
    assert generated.result and store.result
    assert store.symbols == expected and store.complete_writes == 1 and len(llm.requests) == 1
    assert [x.position for x in generated.result.symbols] == list(layout.positions)
    assert store.result["symbols"] == list(reversed(shuffled["symbols"]))

    # Read a v5-style record still stored in the original, permuted order.
    original = json.dumps(shuffled)
    store.claim = ReadingGenerationClaim(
        ReadingGenerationClaimStatus.READY, ready=StoredReadingResult(shuffled, expected)
    )
    replay = await service.generate_preview(store.reading_id, store.user_id, draw)
    assert replay.idempotent and replay.result == generated.result
    assert len(llm.requests) == 1 and store.complete_writes == 1
    assert original == json.dumps(shuffled)
    assert not tarot_numbering_guidance(generated.result, layout.code)
    outcome = PersonaPreviewOutcome(store.reading_id, replay, draw, layout.code)
    copy = TAROT_FLOW.copy
    first = "\n".join(render_preview(outcome, copy))
    baseline = "\n".join(
        render_preview(replace(outcome, free_preview_variant=FreePreviewVariant.BASELINE), copy)
    )
    micro = "\n".join(render_micro_preview(outcome, copy))
    full = "\n".join(render_full(outcome, copy))
    title = SPREAD_TITLES[layout.positions]
    for text in (first, baseline, micro, full):
        assert title in text
    for text in (first, baseline, micro):
        assert generated.result.possible_scenarios[0].conditions[0] not in text
    assert first.count("Трактовка номер") == 1 and "Трактовка номер 1." in first
    assert baseline.index(generated.result.opening) < baseline.index(copy.drawn_symbols_title)
    assert micro.index(generated.result.opening) < micro.index("Карты:")
    assert generated.result.patterns[0] not in micro
    assert "Сценарий 1" not in full
    assert POSITION_TITLES[layout.positions[0]] in first
    assert generated.result.practical_step in first
    for text in (baseline, micro):
        assert "Трактовка номер" not in text and generated.result.practical_step not in text
    assert generated.result.uncertainty_note in full
    for n, card in enumerate(draw, 1):
        role = POSITION_TITLES[card.symbol.position]
        orientation = orientation_label(card.symbol.orientation)
        line = f"{n}. <b>{role}</b>\n<b>{card.display_name}</b> — {orientation}"
        reveal = render_reveal(copy, draw, n)
        assert title in reveal and line in reveal and line in baseline
        assert f"{line}\nТрактовка номер {n}." in full
        arrow = "↓" if card.symbol.orientation is SymbolOrientation.REVERSED else "↑"
        assert f"{card.display_name} {arrow}" in micro and f"{arrow} {orientation}" in micro
        assert len(reveal.encode("utf-16-le")) // 2 <= 1024
        if n < len(draw):
            assert POSITION_TITLES[draw[n].symbol.position] not in reveal


def test_reordering_does_not_hide_invalid_orientation_or_swapped_cards() -> None:
    draw = TarotSymbolDrawer().draw(FIXED_ID, "decision_five_v1")
    payload = json.loads(_valid_payload(draw[::-1]))
    payload["symbols"][0]["symbol_id"] = draw[0].symbol.symbol_id
    payload["symbols"][0]["orientation"] = "upright"
    with pytest.raises(InvalidReadingResultError) as exc:
        ReadingResultValidator().validate(json.dumps(payload), [item.symbol for item in draw])
    assert "symbols.0.symbol_id:mismatch" in exc.value.issues
    assert "symbols.0.orientation:mismatch" in exc.value.issues


@pytest.mark.postgres
async def test_legacy_paid_question_uses_the_displayed_number_but_original_reference(
    payment_db: async_sessionmaker[AsyncSession],
) -> None:
    owner, rid = await paid_reading(payment_db)
    layout = "decision_five_v1"
    draw = TarotSymbolDrawer().draw(rid, layout)
    raw = json.loads(_valid_payload(draw[::-1]))
    cipher = AESGCMSensitiveContentCipher(CIPHER_KEY)
    encrypted = cipher.encrypt_json(ContentPurpose.READING_RESULT, raw)
    async with payment_db.begin() as db:
        await db.execute(
            update(Reading)
            .where(Reading.id == rid)
            .values(
                prompt_version="tarot-reader-v5",
                engine_version="tarot-symbolic-v2",
                symbol_set_code=layout,
            )
        )
        await db.execute(
            update(ReadingPrivateContent)
            .where(ReadingPrivateContent.reading_id == rid)
            .values(result_ciphertext=encrypted)
        )
        for index, item in enumerate(draw):
            db.add(
                ReadingSymbol(
                    reading_id=rid,
                    ordinal=index,
                    symbol_id=item.symbol.symbol_id,
                    orientation=item.symbol.orientation.value,
                    position=item.symbol.position,
                    catalog_version=item.symbol.catalog_version,
                )
            )
    valid = answer_payload(["symbols.4"])
    unsafe = json.dumps({**json.loads(valid), "answer": "Он точно вернётся."}, ensure_ascii=False)
    unsafe_note = json.dumps({**json.loads(valid), "limitations": ["Возьмите кредит."]})
    unsafe_wrong_ref = json.dumps(
        {**json.loads(unsafe), "reading_refs": ["symbols.9"]}, ensure_ascii=False
    )
    malformed = json.dumps(
        {**json.loads(unsafe), "reading_refs": ["symbols.bad"], "PRIVATE_TEST_KEY": "test"},
        ensure_ascii=False,
    )
    llm = SequenceLLM(valid, unsafe, unsafe_note, unsafe_wrong_ref, valid, malformed, valid)
    service = ReadingFollowUpService(
        payment_db,
        cipher,
        llm,
        AnalyticsRecorder(),
        "fake",
        "fake-model",
        prompt_version="reading_followup_v3",
    )
    response = await service.ask(rid, owner, "Как понять первую карту?")
    assert response.status is ReadingFollowUpStatus.COMPLETED
    assert response.remaining_questions == 2 and llm.calls == 1
    instruction = llm.requests[0].system_prompt
    assert "1 → symbols.4" in instruction and "5 → symbols.0" in instruction
    assert "Как понять первую карту?" not in instruction
    assert not tarot_numbering_guidance(ReadingResult.model_validate_json(json.dumps(raw)), "none")
    refused = await service.ask(rid, owner, "Что говорит вторая карта?")
    assert refused.status is ReadingFollowUpStatus.FAILED_RELEASED
    restored = await service.inspect(rid, owner)
    assert restored.remaining_questions == 2 and restored.view == response.view
    repaired = await service.ask(rid, owner, "Как связаны эти карты?")
    assert repaired.status is ReadingFollowUpStatus.COMPLETED
    assert repaired.remaining_questions == 1 and len(llm.requests) == 5
    last = await service.ask(rid, owner, "Что значит третья карта?")
    assert last.status is ReadingFollowUpStatus.COMPLETED and last.remaining_questions == 0
    assert "extra_forbidden" in llm.requests[6].user_prompt
    assert "PRIVATE_TEST_KEY" not in llm.requests[6].user_prompt
    for request in (llm.requests[2], llm.requests[4], llm.requests[6]):
        assert request.repair and request.system_prompt == instruction
        assert "Он точно вернётся" not in request.user_prompt
    async with payment_db() as db:
        assert (
            await db.scalar(
                select(ReadingPrivateContent.result_ciphertext).where(
                    ReadingPrivateContent.reading_id == rid
                )
            )
            == encrypted
        )
