"""The same local day starts a personal forecast and identifies it in both histories."""

from datetime import UTC, date, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import pytest
from aiogram.types import CallbackQuery

from app.bot import (
    consent,
    horoscope_handlers,
    horoscope_intent,
    reading_update,
    reading_update_handlers,
)
from app.bot import reading_story_continuation_handlers as stories
from app.bot.followup_navigation import FollowUpNavigationMiddleware
from app.bot.horoscope_flow import HOROSCOPE_FLOW, history_scope
from app.bot.horoscope_handlers import HoroscopeHandlers
from app.bot.reading_story_context import STORY_CONTINUATION_ID_KEY, story_question_callback
from app.bot.reading_story_handlers import _reading_button
from app.bot.states import (
    HoroscopeStates,
    OnboardingStates,
    ReadingFollowUpStates,
    ReadingUpdateStates,
)
from app.domain.birth_profile import BirthProfileConsentStatus
from app.domain.daily_horoscope import DailyHoroscopeMode, DailyHoroscopePreferenceView
from app.domain.horoscope import HoroscopeScope
from app.domain.reading_history import ReadingHistoryChoice
from app.services.horoscope_reading import HoroscopePreviewRequest, HoroscopeReadingUseCase
from app.services.reading_followup import ReadingFollowUpResultView, ReadingFollowUpStatus
from tests.test_birth_place_lookup import MOSCOW, _service
from tests.test_horoscope_reading import CapturingDraftService, CapturingHoroscopeGeneration
from tests.test_reading_followup_delivery import _OWNER, _USER, ChatSession, _message

_SUNDAY = datetime(2027, 2, 28, 20, 10, tzinfo=UTC)
_MONDAY = datetime(2027, 3, 1, 2, 10, tzinfo=UTC)


@pytest.mark.parametrize(
    ("instant", "zone", "day", "week", "month"),
    [
        (_SUNDAY, "Asia/Yekaterinburg", "03_01", "03_01", "03_01"),
        (_MONDAY, "America/Los_Angeles", "02_28", "02_22", "02_01"),
    ],
)
async def test_freeze_local_forecast_even_when_digest_disabled(
    instant: datetime, zone: str, day: str, week: str, month: str
) -> None:
    drafts = CapturingDraftService()
    preferences = AsyncMock()
    preferences.current.return_value = DailyHoroscopePreferenceView(
        DailyHoroscopeMode.DISABLED, zone, None
    )
    service = HoroscopeReadingUseCase(
        drafts, CapturingHoroscopeGeneration(), preferences=preferences
    )
    with patch("app.services.horoscope_reading.datetime") as clock:
        clock.now.side_effect = instant.astimezone
        for scope in (
            HoroscopeScope.DAY_FORECAST,
            HoroscopeScope.WEEK_FORECAST,
            HoroscopeScope.MONTH_FORECAST,
        ):
            preview = await service.create_preview(
                _OWNER, HoroscopePreviewRequest(scope, "Что учесть?")
            )
            await service.generate_existing_preview(preview.reading_id, _OWNER)
    assert preferences.current.await_count == 3
    assert [request.topic for _, request in drafts.requests] == [
        f"day_forecast__2027_{day}",
        f"week_forecast__2027_{week}",
        f"month_forecast__2027_{month}",
    ]


async def test_explicit_and_natal_dates_are_independent_of_current_timezone() -> None:
    drafts = CapturingDraftService()
    preferences = AsyncMock()
    service = HoroscopeReadingUseCase(
        drafts, CapturingHoroscopeGeneration(), preferences=preferences
    )
    await service.create_preview(
        _OWNER,
        HoroscopePreviewRequest(
            HoroscopeScope.MONTH_FORECAST, "Что учесть?", reference_date=date(2025, 9, 15)
        ),
    )
    await service.create_preview(
        _OWNER, HoroscopePreviewRequest(HoroscopeScope.NATAL_PROFILE, "Что учесть?")
    )
    preferences.current.assert_not_awaited()
    assert [request.topic for _, request in drafts.requests] == [
        "month_forecast__2025_09_01",
        "natal_profile",
    ]


@pytest.mark.parametrize(
    ("topic", "label"),
    [
        ("day_forecast__2027_03_01", "Прогноз на день · 01.03.2027"),
        ("week_forecast__2027_03_01", "Прогноз на неделю с 01.03.2027"),
        ("month_forecast__2027_03_01", "Прогноз на месяц · 03.2027"),
    ],
)
async def test_history_and_story_open_same_frozen_period(
    monkeypatch: pytest.MonkeyPatch, topic: str, label: str
) -> None:
    chat = ChatSession(monkeypatch)
    monkeypatch.setattr(horoscope_handlers, "show_screen", chat.screen)
    item = ReadingHistoryChoice(uuid4(), "astrologer", topic, "preview_ready", _SUNDAY)
    history = AsyncMock()
    history.list_ready.return_value = SimpleNamespace(items=[item], page=0, has_next=False)
    await HoroscopeHandlers()._show_history(
        _message(), _USER.id, chat.state, chat.onboarding, history, page=0
    )
    button = chat.screen.await_args_list[-1].kwargs["reply_markup"].inline_keyboard[0][0]
    assert button.text == label
    assert _reading_button(item).label.endswith(label)
    assert (
        _reading_button(item).open_callback
        == button.callback_data
        == f"astro:history:open:{item.reading_id}"
    )
    assert label in stories._continuation_context("История", item)
    assert history_scope(topic) == topic.split("__", maxsplit=1)[0]


def test_invalid_anchor_does_not_propose_a_new_session() -> None:
    assert history_scope("week_forecast__2027_03_02") is None
    assert history_scope("month_forecast__2027_02_30") is None
    assert history_scope("day_forecast") == "day_forecast"


@pytest.mark.parametrize("path", ["ready", "intake", "no_profile", "decline", "included"])
async def test_forecast_continuation_preserves_story_without_reusing_old_date(
    monkeypatch: pytest.MonkeyPatch, path: str
) -> None:
    chat = ChatSession(monkeypatch)
    for module in (stories, consent, horoscope_handlers, horoscope_intent, reading_update):
        monkeypatch.setattr(module, "show_screen", chat.screen)
    chat.onboarding.analysis_allowed.return_value = path != "intake"
    chat.service.inspect.return_value = (
        ReadingFollowUpResultView(ReadingFollowUpStatus.READY, remaining_questions=1)
        if path == "included"
        else ReadingFollowUpResultView(ReadingFollowUpStatus.EXPIRED)
    )
    history, store, birth = AsyncMock(), AsyncMock(), AsyncMock()
    item = ReadingHistoryChoice(
        uuid4(), "astrologer", "week_forecast__2027_03_01", "full_ready", _SUNDAY
    )
    story_id = uuid4()
    store.get.return_value = SimpleNamespace(
        id=story_id, title="История", reading_ids=(item.reading_id,)
    )
    history.ready_metadata.return_value = [item]
    birth.consent_state.return_value = (
        None
        if path in ("intake", "decline")
        else SimpleNamespace(status=BirthProfileConsentStatus.GRANTED)
    )
    birth.load.return_value = None if path == "no_profile" else object()
    callback = CallbackQuery(
        id="cb",
        chat_instance="chat",
        from_user=_USER,
        message=_message(),
        data=story_question_callback(story_id, item.reading_id),
    )
    service = AsyncMock()
    service.can_continue_from.return_value = True
    await stories.continue_story(
        callback, chat.state, chat.onboarding, store, history, chat.service, service
    )
    chat.service.inspect.assert_awaited_once_with(item.reading_id, _OWNER)
    chat.service.ask.assert_not_awaited()
    handler = HoroscopeHandlers()
    if path == "included":
        assert await chat.state.get_state() == ReadingFollowUpStates.waiting_for_question.state
        birth.consent_state.assert_not_awaited()
        return
    assert await chat.state.get_state() == ReadingUpdateStates.choosing.state
    rows = chat.screen.await_args_list[-1].kwargs["reply_markup"].inline_keyboard
    assert rows[0][0].text == "Перечитать разбор"
    assert rows[0][0].callback_data == f"astro:history:open:{item.reading_id}"
    choices = {b.text: b.callback_data for row in rows for b in row}
    choice = choices["Учесть прошлый вопрос"]
    assert choice.startswith("rfu:new:with:")
    await reading_update_handlers.choose_update(
        callback.model_copy(update={"data": choice}),
        chat.state,
        chat.onboarding,
        history,
        chat.service,
        store,
        service,
        birth,
        30,
    )
    if path == "intake":
        assert await chat.state.get_state() == OnboardingStates.waiting_for_consent.state
        birth.consent_state.assert_not_awaited()
        chat.onboarding.analysis_allowed.return_value = True
        await handler.accept_onboarding_consent(callback, chat.state, chat.onboarding, birth, 30)
    if path in ("intake", "decline"):
        assert await chat.state.get_state() == HoroscopeStates.waiting_for_consent.state
        if path == "decline":
            await handler.decline_consent(callback, chat.state)
            assert not await chat.state.get_data()
            birth.save.assert_not_awaited()
            return
        await handler.grant_consent(callback, chat.state, chat.onboarding, birth, 30)
    if path in ("intake", "no_profile"):
        assert await chat.state.get_state() == HoroscopeStates.waiting_for_birth_date.state
        await chat.state.update_data(
            birth_date="2000-01-01", place=horoscope_handlers._place_payload(MOSCOW)
        )
        await handler.skip_birth_time(
            callback, chat.state, chat.onboarding, birth, _service(), 30, AsyncMock()
        )
        birth.save.assert_awaited_once()
    assert await chat.state.get_state() == ReadingUpdateStates.waiting_for_change.state
    data = await chat.state.get_data()
    assert data[STORY_CONTINUATION_ID_KEY] == str(story_id)
    assert data["topic"] == "week_forecast"
    assert data[reading_update.UPDATE_SOURCE] == str(item.reading_id)
    assert data[reading_update.UPDATE_MODE] == "with"
    assert reading_update.UPDATE_NONCE not in data
    assert "birth_date" not in data
    prompt = chat.screen.await_args_list[-1]
    assert "новый отдельный разбор" in prompt.args[2]
    assert (
        prompt.kwargs["reply_markup"].inline_keyboard[0][0].callback_data
        == f"stories:open:{story_id}:0"
    )


@pytest.mark.parametrize(
    "action", ["menu:more", "daily:settings", "menu:daily", "stories:continue:stale", "/help"]
)
async def test_navigation_discards_story_before_routing(
    action: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    chat = ChatSession(monkeypatch)
    await chat.state.set_state(HoroscopeStates.waiting_for_question)
    await chat.state.update_data({STORY_CONTINUATION_ID_KEY: str(uuid4()), "topic": "day_forecast"})
    event = (
        _message().model_copy(update={"text": action})
        if action.startswith("/")
        else CallbackQuery(
            id="cb", chat_instance="chat", from_user=_USER, message=_message(), data=action
        )
    )
    handler = AsyncMock()
    data = {"state": chat.state, "raw_state": await chat.state.get_state()}
    await FollowUpNavigationMiddleware()(handler, event, data)
    handler.assert_awaited_once()
    assert data["raw_state"] is None
    assert await chat.state.get_state() is None
    assert not await chat.state.get_data()


@pytest.mark.parametrize("action", ["astro:day:focus:work", "astro:day:custom"])
async def test_old_quick_choice_preserves_context_for_the_question_handler(
    action: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    chat = ChatSession(monkeypatch)
    await chat.state.set_state(HoroscopeStates.waiting_for_question)
    story_id = str(uuid4())
    await chat.state.update_data({STORY_CONTINUATION_ID_KEY: story_id})
    event = CallbackQuery(
        id="cb", chat_instance="chat", from_user=_USER, message=_message(), data=action
    )
    data = {"state": chat.state, "raw_state": await chat.state.get_state()}
    await FollowUpNavigationMiddleware()(AsyncMock(), event, data)
    assert (await chat.state.get_data())[STORY_CONTINUATION_ID_KEY] == story_id
    assert await chat.state.get_state() == HoroscopeStates.waiting_for_question.state


async def test_foreign_history_is_unavailable_and_does_not_leave_generating(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    chat = ChatSession(monkeypatch)
    monkeypatch.setattr(horoscope_handlers, "show_screen", chat.screen)
    callback = CallbackQuery(
        id="cb",
        chat_instance="chat",
        from_user=_USER,
        message=_message(),
        data=f"astro:history:open:{uuid4()}",
    )
    use_case = AsyncMock()
    use_case.generate_existing_preview.side_effect = LookupError("not owned")
    await HoroscopeHandlers().open_from_history(
        callback, chat.state, chat.onboarding, use_case, AsyncMock(), "1 сеанс"
    )
    use_case.generate_existing_preview.assert_awaited_once()
    assert chat.screen.await_args_list[-1].args[2] == HOROSCOPE_FLOW.texts.unavailable
    assert await chat.state.get_state() is None
