"""A one-tap forecast is distinct from a typed or continued question."""

from datetime import date
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from aiogram.types import CallbackQuery

from app.bot import daily_personal_topic_handlers as quick
from app.bot import horoscope_handlers, horoscope_intent
from app.bot.states import HoroscopeStates
from app.domain.horoscope import HoroscopeScope
from app.domain.horoscope_topic import HoroscopeTopic
from app.domain.reading import ReadingDraftRequest
from app.services.horoscope_reading import HoroscopePreviewRequest, HoroscopeReadingUseCase
from tests.test_horoscope_reading import CapturingDraftService, CapturingHoroscopeGeneration
from tests.test_reading_followup_delivery import _OWNER, _USER, ChatSession, _message


@pytest.mark.parametrize("focus", ["work", "money", "love", "general"])
async def test_focus_button_uses_its_own_question_even_if_state_changes(
    monkeypatch: pytest.MonkeyPatch, focus: str
) -> None:
    chat = ChatSession(monkeypatch)
    await chat.state.set_state(HoroscopeStates.waiting_for_question)
    await chat.state.set_data(
        {"topic": horoscope_intent.DAY_FORECAST_INTENT, horoscope_intent.DAY_FOCUS_MENU: True}
    )
    drafts = CapturingDraftService()
    use_case = HoroscopeReadingUseCase(drafts, CapturingHoroscopeGeneration())
    monkeypatch.setattr(quick, "ensure_consent", AsyncMock(return_value=True))
    screen = AsyncMock()
    monkeypatch.setattr(horoscope_handlers, "show_screen", screen)
    monkeypatch.setattr(horoscope_handlers.HoroscopeHandlers, "_deliver", AsyncMock())

    async def other_click(_: int) -> object:
        await chat.state.update_data(question="A concurrent question")
        return chat.onboarding.current_user.return_value

    chat.onboarding.current_user.side_effect = other_click
    await quick.choose_personal_day_focus(
        CallbackQuery(
            id="cb",
            chat_instance="chat",
            from_user=_USER,
            message=_message(),
            data=f"astro:day:focus:{focus}",
        ),
        chat.state,
        chat.onboarding,
        use_case,
        AsyncMock(),
        "1 сеанс",
        30,
    )
    assert screen.await_args is not None
    assert screen.await_args.args[2] == "Открываю прогноз на сегодня…"
    ((owner, draft),) = drafts.requests
    assert owner == _OWNER
    assert draft.question == horoscope_intent.PERSONAL_DAILY_FOCUS_QUESTIONS[focus]
    assert draft.personal_day_focus == focus
    assert draft.context is None and draft.continuation_reading_id is None
    assert HoroscopeTopic.parse(draft.topic).scope is HoroscopeScope.DAY_FORECAST


async def test_literal_copy_of_a_focus_is_still_an_independent_question() -> None:
    drafts = CapturingDraftService()
    service = HoroscopeReadingUseCase(drafts, CapturingHoroscopeGeneration())
    question = horoscope_intent.PERSONAL_DAILY_FOCUS_QUESTIONS["work"]
    for source in (None, uuid4()):
        await service.create_preview(
            _OWNER,
            HoroscopePreviewRequest(
                HoroscopeScope.DAY_FORECAST,
                question,
                reference_date=date(2026, 12, 30),
                continuation_reading_id=source,
            ),
        )
        _, request = drafts.requests[-1]
        assert request.topic == "day_forecast__2026_12_30"
        assert request.personal_day_focus is None
        assert request.continuation_reading_id == source


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("personal_day_focus", "unknown"),
        ("personal_day_focus", "money"),
        ("question", "Свободный вопрос?"),
        ("persona_code", "tarot"),
        ("topic", "day_forecast"),
        ("topic", "day_forecast__2026_02_30"),
        ("topic", "week_forecast__2026_12_28"),
        ("context", "Прежняя ситуация"),
        ("continuation_reading_id", uuid4()),
    ],
)
def test_invalid_preset_cannot_be_admitted_as_a_day_draft(field: str, value: object) -> None:
    data = {
        "persona_code": "astrologer",
        "topic": "day_forecast__2026_12_30",
        "personal_day_focus": "work",
        "question": horoscope_intent.PERSONAL_DAILY_FOCUS_QUESTIONS["work"],
        "engine_version": "engine",
        "prompt_version": "prompt",
        "schema_version": "schema",
    }
    ReadingDraftRequest.model_validate(data)
    with pytest.raises(ValueError):
        ReadingDraftRequest.model_validate({**data, field: value})


def test_preview_rejects_mismatched_text_or_non_daily_context() -> None:
    question = horoscope_intent.PERSONAL_DAILY_FOCUS_QUESTIONS["work"]
    with pytest.raises(ValueError, match="personal day preset"):
        HoroscopePreviewRequest(HoroscopeScope.DAY_FORECAST, question, personal_day_focus="love")
    with pytest.raises(ValueError, match="personal day preset"):
        HoroscopePreviewRequest(HoroscopeScope.WEEK_FORECAST, question, personal_day_focus="work")
    with pytest.raises(ValueError, match="personal day preset"):
        HoroscopePreviewRequest(
            HoroscopeScope.DAY_FORECAST,
            question,
            personal_day_focus="work",
            continuation_reading_id=uuid4(),
        )


@pytest.mark.parametrize("chat_type", ["private", "group"])
async def test_personal_day_callbacks_require_the_owners_own_chat(
    monkeypatch: pytest.MonkeyPatch, chat_type: str
) -> None:
    from aiogram.types import Chat

    from app.bot.daily_conversion_handlers import open_personal_daily

    chat = ChatSession(monkeypatch)
    await chat.state.set_state(HoroscopeStates.waiting_for_question)
    initial = {"topic": horoscope_intent.DAY_FORECAST_INTENT, horoscope_intent.DAY_FOCUS_MENU: True}
    await chat.state.set_data(initial)
    message = _message().model_copy(update={"chat": Chat(id=_USER.id + 1, type=chat_type)})
    callback = CallbackQuery(
        id="cb", chat_instance="private", from_user=_USER, message=message, data="daily:personal"
    )
    use_case = AsyncMock()
    await open_personal_daily(callback, chat.state, chat.onboarding, AsyncMock(), 30)
    await quick.choose_personal_day_focus(
        callback.model_copy(update={"data": "astro:day:focus:work"}),
        chat.state,
        chat.onboarding,
        use_case,
        AsyncMock(),
        "1 сеанс",
        30,
    )
    await quick.ask_custom_personal_day_question(
        callback.model_copy(update={"data": "astro:day:custom"}), chat.state
    )
    use_case.create_preview.assert_not_awaited()
    assert await chat.state.get_data() == initial


async def test_delayed_focus_after_custom_keeps_free_input(monkeypatch: pytest.MonkeyPatch) -> None:
    chat = ChatSession(monkeypatch)
    await chat.state.set_state(HoroscopeStates.waiting_for_question)
    await chat.state.set_data({"topic": "day_forecast", horoscope_intent.DAY_FOCUS_MENU: True})
    monkeypatch.setattr(quick, "ensure_consent", AsyncMock(return_value=True))
    monkeypatch.setattr(quick, "show_screen", AsyncMock())
    use_case = AsyncMock()
    callback = CallbackQuery(
        id="cb", chat_instance="chat", from_user=_USER, message=_message(), data="astro:day:custom"
    )
    await quick.ask_custom_personal_day_question(callback, chat.state)
    await quick.choose_personal_day_focus(
        callback.model_copy(update={"data": "astro:day:focus:work"}),
        chat.state,
        chat.onboarding,
        use_case,
        AsyncMock(),
        "1 сеанс",
        30,
    )
    use_case.create_preview.assert_not_awaited()
    assert await chat.state.get_state() == HoroscopeStates.waiting_for_question.state
    assert not quick.is_personal_day_context(await chat.state.get_data())
