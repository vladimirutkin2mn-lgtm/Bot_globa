"""Only a complete free preview accepted by Telegram may signal exposure."""

from dataclasses import replace
from unittest.mock import AsyncMock

import pytest
from aiogram.fsm.context import FSMContext

from app.bot import horoscope_handlers, persona_handlers
from app.bot.horoscope_renderer import HoroscopeRenderer
from app.bot.persona_flow import PersonaReadingBundle
from app.bot.persona_flows import TAROT_FLOW
from app.bot.reading_return import DISPLAYED_READING, ReadingReturnFilter
from app.domain.conversion_experiment import FreePreviewVariant
from app.services.numa_reading_funnel_signal import consume_free_answer_signal
from app.services.persona_reading import PersonaPreviewOutcome
from app.services.preview_entitlement import ReadingPreviewVisibility
from tests.test_persona_telegram import _outcome
from tests.test_reading_followup_delivery import _OWNER, ChatSession, _message
from tests.test_reading_session_display import _astro


@pytest.fixture
def chat(monkeypatch: pytest.MonkeyPatch) -> ChatSession:
    session = ChatSession(monkeypatch)
    monkeypatch.setattr(persona_handlers, "answer_scene", session.artifact)
    monkeypatch.setattr(horoscope_handlers, "send_artifact", session.artifact)
    return session


async def _send_tarot(chat: ChatSession, outcome: PersonaPreviewOutcome) -> None:
    memory = AsyncMock()
    memory.should_offer_consent.return_value = False
    bundle = PersonaReadingBundle(AsyncMock(), AsyncMock(), "49 ₽", memory)
    await persona_handlers.PersonaReadingHandlers(TAROT_FLOW)._deliver(
        _message(), chat.state, outcome, bundle, _OWNER
    )


@pytest.mark.parametrize("visibility", list(ReadingPreviewVisibility))
async def test_only_free_preview_signals_the_rendered_variant(
    chat: ChatSession, visibility: ReadingPreviewVisibility
) -> None:
    outcome = replace(
        _outcome(with_symbols=True),
        visibility=visibility,
        free_preview_variant=FreePreviewVariant.COMPLETE,
    )
    await _send_tarot(chat, outcome)
    chat.artifact.assert_awaited_once()
    assert await chat.state.get_data() == {DISPLAYED_READING: str(outcome.reading_id)}
    signal = consume_free_answer_signal()
    if visibility is ReadingPreviewVisibility.PREVIEW:
        assert signal is not None
        assert (signal.user_id, signal.reading_id) == (_OWNER, outcome.reading_id)
        assert signal.variant is FreePreviewVariant.COMPLETE
    else:
        assert signal is None


async def test_last_chunk_failure_then_successful_retry(chat: ChatSession) -> None:
    outcome = replace(
        _outcome(with_symbols=True, long=True), free_preview_variant=FreePreviewVariant.BASELINE
    )
    chat.text.side_effect = TimeoutError
    with pytest.raises(TimeoutError):
        await _send_tarot(chat, outcome)
    chat.artifact.assert_awaited_once()
    assert chat.text.await_args_list[-1].kwargs["reply_markup"] is not None
    assert consume_free_answer_signal() is None
    assert DISPLAYED_READING not in await chat.state.get_data()

    chat.text.side_effect = None
    await _send_tarot(chat, outcome)
    signal = consume_free_answer_signal()
    assert signal is not None
    assert (signal.user_id, signal.reading_id) == (_OWNER, outcome.reading_id)
    assert signal.variant is FreePreviewVariant.BASELINE
    assert await ReadingReturnFilter()(_message(), chat.state) == {
        DISPLAYED_READING: outcome.reading_id
    }
    assert consume_free_answer_signal() is None


@pytest.mark.parametrize(
    "visibility", [ReadingPreviewVisibility.PREVIEW, ReadingPreviewVisibility.LOCKED]
)
async def test_screen_cleanup_failure_keeps_accepted_preview(
    chat: ChatSession, monkeypatch: pytest.MonkeyPatch, visibility: ReadingPreviewVisibility
) -> None:
    outcome = replace(_outcome(with_symbols=True), visibility=visibility)
    cleanup = AsyncMock(side_effect=TimeoutError)
    monkeypatch.setattr(persona_handlers, "forget_screen", cleanup)
    await _send_tarot(chat, outcome)
    cleanup.assert_awaited_once_with(chat.state)
    chat.artifact.assert_awaited_once()
    assert await ReadingReturnFilter()(_message(), chat.state) == {
        DISPLAYED_READING: outcome.reading_id
    }
    signal = consume_free_answer_signal()
    if visibility is ReadingPreviewVisibility.PREVIEW:
        assert signal is not None and signal.reading_id == outcome.reading_id
    else:
        assert signal is None
    assert consume_free_answer_signal() is None


async def test_late_cleanup_failure_does_not_overwrite_a_new_form(
    chat: ChatSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def cleanup(state: FSMContext) -> None:
        await state.set_state("active")
        await state.set_data({"field": "value"})
        raise TimeoutError

    monkeypatch.setattr(persona_handlers, "forget_screen", cleanup)
    await _send_tarot(chat, _outcome(with_symbols=True))
    assert await chat.state.get_state() == "active"
    assert await chat.state.get_data() == {"field": "value"}
    assert consume_free_answer_signal() is not None


@pytest.mark.parametrize("visibility", list(ReadingPreviewVisibility))
async def test_astrology_preview_signals_delivery_without_experiment(
    chat: ChatSession, visibility: ReadingPreviewVisibility
) -> None:
    outcome = replace(_astro(), visibility=visibility)
    await horoscope_handlers.HoroscopeHandlers()._deliver(
        _message(),
        chat.state,
        outcome,
        HoroscopeRenderer(),
        "49 ₽",
        user_id=_OWNER,
        oracle_memory=None,
    )
    chat.artifact.assert_awaited_once()
    assert await chat.state.get_data() == {DISPLAYED_READING: str(outcome.reading_id)}
    signal = consume_free_answer_signal()
    if visibility is ReadingPreviewVisibility.PREVIEW:
        assert signal is not None
        assert (signal.user_id, signal.reading_id) == (_OWNER, outcome.reading_id)
        assert signal.variant is None
    else:
        assert signal is None
