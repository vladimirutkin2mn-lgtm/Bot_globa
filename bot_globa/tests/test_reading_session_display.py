"""Follow the actual Telegram presentation path, using synthetic generated readings."""

import json
from dataclasses import replace
from datetime import UTC, datetime
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from aiogram.types import InlineKeyboardMarkup

from app.bot import horoscope_handlers, persona_handlers
from app.bot.horoscope_flow import HOROSCOPE_FLOW
from app.bot.horoscope_renderer import HoroscopeRenderer
from app.bot.persona_flow import FOLLOWUP_BUTTON, PersonaFlow, PersonaReadingBundle, ReadingFlow
from app.bot.persona_flows import LOVE_ORACLE_FLOW, MVP_READING_FLOWS, TAROT_FLOW
from app.bot.reading_offer import SESSION_TERMS, USE_SESSION
from app.bot.reading_renderer import TARGET_CHUNK
from app.domain.conversion_experiment import FreePreviewVariant
from app.domain.horoscope import AstrologyReadingResult
from app.services.horoscope_generation import HoroscopeGenerationResult, HoroscopeGenerationStatus
from app.services.horoscope_reading import HoroscopePreviewOutcome, HoroscopeReadingUseCase
from app.services.persona_reading import PersonaReadingUseCase
from app.services.preview_entitlement import ReadingPreviewVisibility
from app.services.reading_followup import ReadingFollowUpResultView, ReadingFollowUpStatus
from app.services.reading_offer import ReadingAction
from tests.horoscope_helpers import sample_fact_bundle, valid_horoscope_payload
from tests.test_persona_telegram import _outcome
from tests.test_personal_astrology_question import _chat, _click
from tests.test_reading_followup_delivery import (
    _ANSWER,
    _OWNER,
    ChatSession,
    _message,
    _replay_button,
)

_FLOWS = (*MVP_READING_FLOWS, HOROSCOPE_FLOW)
_UNTIL = datetime(2027, 1, 1, 21, 45, tzinfo=UTC)


def _astro() -> HoroscopePreviewOutcome:
    facts = sample_fact_bundle()
    result = AstrologyReadingResult.model_validate_json(json.dumps(valid_horoscope_payload(facts)))
    return HoroscopePreviewOutcome(
        uuid4(), HoroscopeGenerationResult(HoroscopeGenerationStatus.COMPLETED, result, facts)
    )


def _delivery(chat: ChatSession) -> tuple[list[str], InlineKeyboardMarkup]:
    first = chat.artifact.await_args_list[-1]
    parts = [first.args[2], *(call.args[0] for call in chat.text.await_args_list)]
    assert all(len(part.encode("utf-16-le")) // 2 <= TARGET_CHUNK for part in parts)
    calls = [first, *chat.text.await_args_list]
    assert all(call.kwargs["reply_markup"] is None for call in calls[:-1])
    markup = calls[-1].kwargs["reply_markup"]
    assert isinstance(markup, InlineKeyboardMarkup)
    return parts, markup


@pytest.mark.parametrize(
    "action", [ReadingAction.USE_SESSION, ReadingAction.BUY, ReadingAction.CHECK]
)
async def test_terms_are_next_to_the_action_in_all_eleven_previews(
    monkeypatch: pytest.MonkeyPatch, action: ReadingAction
) -> None:
    chat, _ = _chat(monkeypatch)
    monkeypatch.setattr(persona_handlers, "answer_scene", chat.artifact)
    monkeypatch.setattr(horoscope_handlers, "send_artifact", chat.artifact)
    count = 0
    for flow in _FLOWS:
        modes = [
            (ReadingPreviewVisibility.PREVIEW, FreePreviewVariant.BASELINE),
            (ReadingPreviewVisibility.LOCKED, FreePreviewVariant.COMPLETE),
        ]
        if isinstance(flow, PersonaFlow):
            modes.append((ReadingPreviewVisibility.PREVIEW, FreePreviewVariant.COMPLETE))
        for visibility, variant in modes:
            chat.text.reset_mock()
            if isinstance(flow, PersonaFlow):
                outcome = replace(
                    _outcome(with_symbols=flow is TAROT_FLOW, long=True),
                    action=action,
                    visibility=visibility,
                    free_preview_variant=variant,
                )
                bundle = PersonaReadingBundle(AsyncMock(), AsyncMock(), "49 ₽", AsyncMock())
                await persona_handlers.PersonaReadingHandlers(flow)._deliver(
                    _message(), chat.state, outcome, bundle, _OWNER, continuation_story_id=uuid4()
                )
            else:
                await horoscope_handlers.HoroscopeHandlers()._deliver(
                    _message(),
                    chat.state,
                    replace(_astro(), action=action, visibility=visibility),
                    HoroscopeRenderer(),
                    "49 ₽",
                    user_id=_OWNER,
                    oracle_memory=None,
                    continuation_story_id=uuid4(),
                )
            parts, markup = _delivery(chat)
            label = markup.inline_keyboard[1][0].text
            assert (
                label
                == {
                    ReadingAction.USE_SESSION: USE_SESSION,
                    ReadingAction.BUY: "Купить сеанс — 49 ₽",
                    ReadingAction.CHECK: "Проверить доступ к разбору",
                }[action]
            )
            assert SESSION_TERMS not in "".join(parts[:-1])
            assert parts[-1].count(SESSION_TERMS) == int(action is not ReadingAction.CHECK)
            count += 1
    assert count == 11


async def _reopen(chat: ChatSession, flow: ReadingFlow, reading_id: UUID) -> None:
    entitlements, generation = AsyncMock(), AsyncMock()
    entitlements.resolve_reading_visibility.return_value = ReadingPreviewVisibility.FULL
    callback = _click(flow.callback("history", "open", str(reading_id)))
    if isinstance(flow, PersonaFlow):
        generation.generate_preview.return_value = _outcome(
            with_symbols=flow is TAROT_FLOW
        ).generation
        case = PersonaReadingUseCase.from_services(
            flow.persona_code,
            AsyncMock(),
            generation,
            entitlements=entitlements,
            followups=chat.service,
        )
        monetized, memory = AsyncMock(), AsyncMock()
        memory.should_offer_consent.return_value = False
        await persona_handlers.PersonaReadingHandlers(flow).open_from_history(
            callback,
            chat.state,
            chat.onboarding,
            {flow.persona_code: PersonaReadingBundle(case, monetized, "49 ₽", memory)},
        )
        monetized.unlock_full.assert_not_awaited()
    else:
        generation.generate_preview.return_value = _astro().generation
        astro = HoroscopeReadingUseCase.from_services(
            AsyncMock(), generation, entitlements=entitlements, followups=chat.service
        )
        await horoscope_handlers.HoroscopeHandlers().open_from_history(
            callback, chat.state, chat.onboarding, astro, HoroscopeRenderer(), "49 ₽"
        )
    chat.service.inspect.assert_awaited_once_with(reading_id, _OWNER)
    chat.service.ask.assert_not_awaited()


@pytest.mark.parametrize("flow", _FLOWS, ids=lambda flow: flow.namespace)
@pytest.mark.parametrize(
    ("status", "left", "snippet", "button"),
    [
        (ReadingFollowUpStatus.READY, 3, "Осталось 3 из 3", FOLLOWUP_BUTTON),
        (ReadingFollowUpStatus.COMPLETED, 1, "Осталось 1 из 3", FOLLOWUP_BUTTON),
        (
            ReadingFollowUpStatus.COMPLETED,
            0,
            "Все 3 уточнения использованы",
            "Последний ответ или новый разбор",
        ),
        (
            ReadingFollowUpStatus.EXPIRED,
            2,
            "Перечитать разбор можно без списания",
            "Продолжить в новом разборе",
        ),
        (ReadingFollowUpStatus.PROCESSING, 0, "Готовлю ответ", "Проверить статус"),
        (ReadingFollowUpStatus.NOT_ELIGIBLE, 0, "недоступны", None),
        (None, 0, "Не удалось проверить", "Проверить уточнения"),
    ],
)
async def test_history_uses_current_allowance_and_preserves_paid_text_and_replay(
    monkeypatch: pytest.MonkeyPatch,
    flow: ReadingFlow,
    status: ReadingFollowUpStatus | None,
    left: int,
    snippet: str,
    button: str | None,
) -> None:
    chat, _ = _chat(monkeypatch)
    monkeypatch.setattr(persona_handlers, "show_screen", chat.screen)
    monkeypatch.setattr(persona_handlers, "show_thinking", AsyncMock())
    monkeypatch.setattr(persona_handlers, "answer_scene", chat.artifact)
    monkeypatch.setattr(horoscope_handlers, "send_artifact", chat.artifact)
    if status is None:
        chat.service.inspect.side_effect = RuntimeError("private error")
    else:
        chat.service.inspect.return_value = ReadingFollowUpResultView(
            status,
            _ANSWER if status is ReadingFollowUpStatus.COMPLETED else None,
            remaining_questions=left,
            session_expires_at=_UNTIL,
        )
    await _reopen(chat, flow, _ANSWER.reading_id)
    parts, markup = _delivery(chat)
    text = "\n".join(parts)
    assert snippet in parts[-1] and SESSION_TERMS not in text
    assert _ANSWER.answer not in text and "private error" not in text
    assert ("02.01 00:45 МСК" in text) == (
        status
        in (
            ReadingFollowUpStatus.READY,
            ReadingFollowUpStatus.COMPLETED,
            ReadingFollowUpStatus.PROCESSING,
        )
    )
    if flow is LOVE_ORACLE_FLOW:
        assert (flow.copy.session_tip in text) == (button == FOLLOWUP_BUTTON)
    buttons = {b.callback_data: b.text for row in markup.inline_keyboard for b in row}
    data = f"rfu:ask:{_ANSWER.reading_id}"
    assert buttons.get(data) == button
    assert "menu:readings" in buttons and USE_SESSION not in buttons.values()
    if status is ReadingFollowUpStatus.COMPLETED and left == 0:
        await chat.click(data)
        await chat.click(_replay_button(chat.screen.await_args_list[-1].kwargs["reply_markup"]))
        assert _ANSWER.answer in chat.artifact.await_args_list[-1].args[2]
        chat.service.ask.assert_not_awaited()


async def test_unavailable_check_drops_stale_input_and_keeps_exact_replay(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    chat = ChatSession(monkeypatch)
    chat.service.inspect.return_value = ReadingFollowUpResultView(
        ReadingFollowUpStatus.READY, remaining_questions=2
    )
    await chat.click(f"rfu:ask:{uuid4()}")
    assert await chat.state.get_state()
    start = f"rfu:ask:{_ANSWER.reading_id}"
    chat.service.inspect.side_effect = RuntimeError("secret marker")
    await chat.click(start)
    assert await chat.state.get_state() is None
    retry = chat.text.await_args_list[-1].kwargs["reply_markup"].inline_keyboard
    assert retry[0][0].callback_data == start
    assert retry[0][0].text == "Проверить уточнения"
    assert not (await chat.state.get_data()).get("reading_id")
    chat.service.inspect.side_effect = None
    chat.service.inspect.return_value = ReadingFollowUpResultView(
        ReadingFollowUpStatus.COMPLETED, _ANSWER, remaining_questions=0
    )
    await chat.click(start)
    replay = _replay_button(chat.screen.await_args_list[-1].kwargs["reply_markup"])
    chat.service.inspect.side_effect = RuntimeError("secret marker")
    await chat.click(replay)
    assert "ту же кнопку" in chat.text.await_args_list[-1].args[0]
    assert "secret marker" not in caplog.text
    chat.artifact.assert_not_awaited()
    chat.service.inspect.side_effect = None
    await chat.click(replay)
    assert _ANSWER.answer in chat.artifact.await_args_list[-1].args[2]
    chat.service.ask.assert_not_awaited()
