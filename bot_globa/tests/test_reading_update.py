"""A separate reading is always an explicit choice tied to one paid source."""

from dataclasses import replace
from datetime import UTC, datetime
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from aiogram.fsm.state import State
from aiogram.types import CallbackQuery, InlineKeyboardMarkup

from app.bot import consent, core_handlers, love_intake
from app.bot import reading_update as ui
from app.bot import reading_update_handlers as updates
from app.bot.followup_navigation import FollowUpNavigationMiddleware
from app.bot.persona_flow import PersonaFlow
from app.bot.persona_flows import MVP_READING_FLOWS
from app.bot.persona_handlers import PersonaReadingHandlers
from app.bot.reading_followup_handlers import ReadingFollowUpHandlers
from app.bot.reading_safety_middleware import ReadingSafetyHandoffMiddleware
from app.bot.states import OnboardingStates, ReadingFollowUpStates, ReadingUpdateStates
from app.domain.reading_history import ReadingHistoryChoice
from app.services.reading_followup import ReadingFollowUpResultView, ReadingFollowUpStatus
from tests.test_reading_followup_delivery import _USER, ChatSession, _message


class UpdateChat(ChatSession):
    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        super().__init__(monkeypatch)
        self.item = ReadingHistoryChoice(
            uuid4(), "tarot_reader", "decision", "full_ready", datetime.now(UTC)
        )
        self.service.inspect.return_value = ReadingFollowUpResultView(
            ReadingFollowUpStatus.EXPIRED, remaining_questions=2
        )
        self.readings, self.history, self.stories = AsyncMock(), AsyncMock(), AsyncMock()
        self.history.ready_metadata.return_value = (self.item,)
        self.onboarding.analysis_allowed.return_value = True
        self.readings.can_continue_from.return_value = True
        self.generate = AsyncMock()
        monkeypatch.setattr(PersonaReadingHandlers, "_generate_new", self.generate)
        monkeypatch.setattr(ui, "show_screen", self.screen)

    def query(self, action: str) -> CallbackQuery:
        return CallbackQuery(
            id="cb", from_user=_USER, chat_instance="private", message=_message(), data=action
        )

    async def open_result(self) -> dict[str, str]:
        await ReadingFollowUpHandlers().start(
            self.query(f"rfu:ask:{self.item.reading_id}"),
            self.state,
            self.onboarding,
            self.service,
            self.readings,
        )
        markup: InlineKeyboardMarkup = self.screen.await_args_list[-1].kwargs["reply_markup"]
        return {
            b.text: b.callback_data
            for row in markup.inline_keyboard
            for b in row
            if b.callback_data
        }

    async def choose(self, action: str) -> None:
        await updates.router.propagate_event(
            "callback_query",
            self.query(action),
            state=self.state,
            onboarding=self.onboarding,
            reading_history=self.history,
            reading_followups=self.service,
            reading_stories=self.stories,
            reading_service=self.readings,
            birth_profile_service=AsyncMock(),
            privacy_retention_days=30,
        )

    async def submit(self, **changes: object) -> None:
        await updates.router.propagate_event(
            "message",
            _message().model_copy(update=changes),
            state=self.state,
            raw_state=await self.state.get_state(),
            onboarding=self.onboarding,
            reading_history=self.history,
            reading_followups=self.service,
            reading_stories=self.stories,
            reading_service=self.readings,
            persona_readings={},
            horoscope_questions=AsyncMock(),
            privacy_retention_days=30,
        )


@pytest.mark.parametrize("include", [True, False])
async def test_expired_even_with_remaining_questions_requires_an_explicit_choice(
    monkeypatch: pytest.MonkeyPatch, include: bool
) -> None:
    chat = UpdateChat(monkeypatch)
    previous = (await chat.open_result())["Учесть прошлый вопрос"]
    buttons = await chat.open_result()
    assert "1 сеанс" in chat.screen.await_args_list[-1].args[2]
    assert all(len(x.encode()) <= 64 for x in buttons.values())
    await chat.choose(previous)
    await chat.submit()
    chat.generate.assert_not_awaited()
    assert await chat.state.get_state() == ReadingUpdateStates.choosing.state
    choice = buttons["Учесть прошлый вопрос" if include else "Начать без прошлого вопроса"]
    await chat.choose(choice)
    assert await chat.state.get_state() == ReadingUpdateStates.waiting_for_change.state
    data = await chat.state.get_data()
    assert data[ui.UPDATE_SOURCE] == str(chat.item.reading_id)
    assert data[ui.UPDATE_MODE] == ("with" if include else "fresh")
    assert set(data) == {ui.UPDATE_SOURCE, ui.UPDATE_MODE, ui.UPDATE_DEADLINE, "topic"}
    await chat.choose(
        buttons["Учесть прошлый вопрос" if not include else "Начать без прошлого вопроса"]
    )
    await chat.submit()
    chat.generate.assert_awaited_once()
    assert chat.generate.await_args_list[-1].kwargs["continuation_reading_id"] == (
        chat.item.reading_id if include else None
    )
    chat.service.ask.assert_not_awaited()


@pytest.mark.parametrize(
    "change", ["expired", "deleted", "unavailable", "active", "navigation", "consent"]
)
async def test_choice_never_silently_falls_back_or_starts_an_unrelated_reading(
    monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    chat = UpdateChat(monkeypatch)
    action = (await chat.open_result())["Учесть прошлый вопрос"]
    await chat.choose(action)
    if change == "expired":
        await chat.state.update_data({ui.UPDATE_DEADLINE: 0})
    elif change == "deleted":
        chat.history.ready_metadata.return_value = ()
    elif change == "unavailable":
        chat.readings.can_continue_from.return_value = False
    elif change == "active":
        chat.service.inspect.return_value = ReadingFollowUpResultView(
            ReadingFollowUpStatus.READY, remaining_questions=1
        )
    elif change == "navigation":
        await FollowUpNavigationMiddleware()(
            AsyncMock(),
            chat.query("astro:day:focus:love"),
            {"state": chat.state, "raw_state": await chat.state.get_state()},
        )
    else:
        chat.onboarding.current_user.return_value = None
    await chat.submit()
    await chat.choose(action)
    assert await chat.state.get_state() != ReadingUpdateStates.waiting_for_change.state
    chat.generate.assert_not_awaited()
    chat.service.ask.assert_not_awaited()


async def test_active_session_shows_true_deadline_and_never_offers_new_spend(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    chat = UpdateChat(monkeypatch)
    chat.service.inspect.return_value = ReadingFollowUpResultView(
        ReadingFollowUpStatus.READY,
        remaining_questions=2,
        session_expires_at=datetime(2026, 12, 30, 22, 15, tzinfo=UTC),
    )
    buttons = await chat.open_result()
    text = chat.screen.await_args_list[-1].args[2]
    assert "31.12 01:15 МСК" in text and "Осталось вопросов — 2" in text
    assert not any(a.startswith(ui.UPDATE_PREFIX) for a in buttons.values())
    assert await chat.state.get_state() == ReadingFollowUpStates.waiting_for_question.state
    chat.readings.can_continue_from.assert_not_awaited()


@pytest.mark.parametrize(
    "state", [ReadingUpdateStates.choosing, ReadingUpdateStates.waiting_for_change]
)
async def test_crisis_while_choosing_or_typing_clears_the_selected_question(
    monkeypatch: pytest.MonkeyPatch, state: State
) -> None:
    chat = UpdateChat(monkeypatch)
    action = (await chat.open_result())["Учесть прошлый вопрос"]
    if state == ReadingUpdateStates.waiting_for_change:
        await chat.choose(action)
    assert await chat.state.get_state() == state.state
    handler = AsyncMock()
    await ReadingSafetyHandoffMiddleware()(
        handler,
        _message().model_copy(update={"text": "Я хочу покончить с собой"}),
        {"state": chat.state},
    )
    handler.assert_not_awaited()
    assert not await chat.state.get_data()


@pytest.mark.parametrize(
    "text", ["Привет", "🙏", "Как купить ещё один разбор?", "Сколько вопросов осталось?"]
)
async def test_service_message_cannot_start_a_separate_reading(
    monkeypatch: pytest.MonkeyPatch, text: str
) -> None:
    chat = UpdateChat(monkeypatch)
    await chat.choose((await chat.open_result())["Учесть прошлый вопрос"])
    before = await chat.state.get_data()
    chat.text.reset_mock()
    await chat.submit(text=text)
    chat.text.assert_awaited_once()
    assert await chat.state.get_state() == ReadingUpdateStates.waiting_for_change.state
    assert await chat.state.get_data() == before
    chat.generate.assert_not_awaited()
    chat.service.ask.assert_not_awaited()


@pytest.mark.parametrize(
    "text", ["Начать без прошлого вопроса", "Без прошлого вопроса", "Не учитывай диалог"]
)
async def test_text_can_withdraw_the_prior_question_before_a_new_reading(
    monkeypatch: pytest.MonkeyPatch, text: str
) -> None:
    chat = UpdateChat(monkeypatch)
    await chat.choose((await chat.open_result())["Учесть прошлый вопрос"])
    before = await chat.state.get_data()
    await chat.submit(text=text)
    chat.generate.assert_not_awaited()
    assert await chat.state.get_data() == {**before, ui.UPDATE_MODE: "fresh"}
    await chat.submit()
    chat.generate.assert_awaited_once()
    assert chat.generate.await_args_list[-1].kwargs["continuation_reading_id"] is None


@pytest.mark.parametrize(
    "text",
    ["Не отправляй наш диалог в ИИ", "Сотри наш разговор", "Никому не пересылай мои сообщения"],
)
async def test_do_not_share_request_closes_update_without_submitting(
    monkeypatch: pytest.MonkeyPatch, text: str
) -> None:
    chat = UpdateChat(monkeypatch)
    await chat.choose((await chat.open_result())["Учесть прошлый вопрос"])
    await chat.submit(text=text)
    chat.generate.assert_not_awaited()
    chat.service.ask.assert_not_awaited()
    assert await chat.state.get_state() is None
    assert not await chat.state.get_data()


@pytest.mark.parametrize("case", ["cancel", "forward", "contact"])
async def test_new_reading_blocks_forwarded_and_private_text_before_dispatch(
    monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    chat = UpdateChat(monkeypatch)
    home = AsyncMock()
    monkeypatch.setattr(love_intake, "show_home", home)
    await chat.choose((await chat.open_result())["Учесть прошлый вопрос"])
    if case == "cancel":
        await chat.submit(text="Отмена")
        home.assert_awaited_once()
        assert not await chat.state.get_data()
    else:
        if case == "contact":
            await chat.submit(text="Мой контакт @sample_account")
        else:
            await chat.submit(forward_origin=object())
        assert love_intake.PRIVACY_HINT in chat.text.await_args_list[-1].args
        assert await chat.state.get_state() == ReadingUpdateStates.waiting_for_change.state
    chat.generate.assert_not_awaited()
    chat.service.ask.assert_not_awaited()


@pytest.mark.parametrize("flow", MVP_READING_FLOWS, ids=lambda f: f.namespace)
async def test_consent_details_preserve_the_chosen_question_for_the_matching_practice(
    monkeypatch: pytest.MonkeyPatch, flow: PersonaFlow
) -> None:
    chat = UpdateChat(monkeypatch)
    for module in (consent, core_handlers):
        monkeypatch.setattr(module, "show_screen", chat.screen)
    chat.item = replace(
        chat.item, persona_code=flow.persona_code, topic=next(iter(flow.topic_labels))
    )
    chat.history.ready_metadata.return_value = (chat.item,)
    chat.onboarding.analysis_allowed.return_value = False
    await chat.choose((await chat.open_result())["Учесть прошлый вопрос"])
    assert await chat.state.get_state() == OnboardingStates.waiting_for_consent.state
    middleware = FollowUpNavigationMiddleware()
    for action in ("privacy:details", "privacy:back", "onboarding:consent"):
        cb = chat.query(f"{action}:{flow.namespace}")
        await middleware(
            AsyncMock(), cb, {"state": chat.state, "raw_state": await chat.state.get_state()}
        )
        assert (await chat.state.get_data())[ui.UPDATE_SOURCE] == str(chat.item.reading_id)
        if action == "privacy:details":
            await core_handlers.privacy_screen(cb, chat.state, 30)
        elif action == "privacy:back":
            await core_handlers.privacy_back_to_consent(cb, chat.state, 30)
        else:
            await PersonaReadingHandlers(flow).accept_onboarding_consent(
                cb, chat.state, chat.onboarding
            )
    assert await chat.state.get_state() == ReadingUpdateStates.waiting_for_change.state
    chat.onboarding.analysis_allowed.return_value = True
    await chat.submit()
    chat.generate.assert_awaited_once()
    assert (
        chat.generate.await_args_list[-1].kwargs["continuation_reading_id"] == chat.item.reading_id
    )


async def test_cancel_before_choice_invalidates_both_new_reading_actions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    chat = UpdateChat(monkeypatch)
    home = AsyncMock()
    monkeypatch.setattr(love_intake, "show_home", home)
    actions = await chat.open_result()
    await chat.submit(text="Отмена")
    home.assert_awaited_once()
    for key in ("Учесть прошлый вопрос", "Начать без прошлого вопроса"):
        await chat.choose(actions[key])
        assert await chat.state.get_state() is None
        assert not await chat.state.get_data()
    chat.history.ready_metadata.assert_not_awaited()
    chat.generate.assert_not_awaited()
