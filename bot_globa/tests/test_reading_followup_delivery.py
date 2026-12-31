"""A paid follow-up stays recoverable if Telegram misses the saved answer."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from html import unescape
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from aiogram.exceptions import TelegramNetworkError
from aiogram.fsm.context import FSMContext
from aiogram.fsm.storage.base import StorageKey
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.methods import SendMessage
from aiogram.types import CallbackQuery, Chat, InlineKeyboardMarkup, Message, User

from app.bot import consent
from app.bot import reading_followup_handlers as handlers
from app.bot.followup_navigation import FollowUpNavigationMiddleware
from app.bot.reading_renderer import TELEGRAM_LIMIT
from app.bot.reading_return import DISPLAYED_READING
from app.bot.reading_story_context import story_question_callback
from app.bot.states import OnboardingStates, ReadingFollowUpStates, ReadingUpdateStates
from app.services.reading_followup import (
    ReadingFollowUpResultView,
    ReadingFollowUpStatus,
    ReadingFollowUpView,
)

_OWNER = uuid4()
_USER = User(id=42, is_bot=False, first_name="Test")
_ANSWER = ReadingFollowUpView(
    uuid4(), "Что проверить?", "Проверить детали.", ("Оговорка",), False, datetime.now(UTC)
)
_START = f"rfu:ask:{_ANSWER.reading_id}"


def _message(chat_type: str = "private") -> Message:
    return Message(
        message_id=1,
        chat=Chat(id=_USER.id, type=chat_type),
        date=datetime.now(UTC),
        from_user=_USER,
        text=_ANSWER.question,
    )


def _replay_button(markup: InlineKeyboardMarkup) -> str:
    button = markup.inline_keyboard[0][0]
    assert button.text == "Показать последний ответ"
    data = button.callback_data
    assert data is not None and len(data.encode()) <= 64
    return data


class ChatSession:
    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.router = handlers.create_reading_followup_router()
        self.state = FSMContext(MemoryStorage(), StorageKey(1, _USER.id, _USER.id))
        self.onboarding = AsyncMock()
        self.onboarding.current_user.return_value = SimpleNamespace(
            id=_OWNER, privacy_status="active"
        )
        self.service = AsyncMock()
        self.screen, self.artifact, self.text = AsyncMock(), AsyncMock(), AsyncMock()
        monkeypatch.setattr(CallbackQuery, "answer", AsyncMock())
        monkeypatch.setattr(Message, "answer", self.text)
        monkeypatch.setattr(handlers, "show_screen", self.screen)
        monkeypatch.setattr(handlers, "show_thinking", AsyncMock())
        monkeypatch.setattr(handlers, "send_artifact", self.artifact)

    async def click(self, data: str, chat_type: str = "private") -> None:
        callback = CallbackQuery(
            id="cb", chat_instance="chat", from_user=_USER, message=_message(chat_type), data=data
        )
        await self.router.propagate_event(
            "callback_query",
            callback,
            state=self.state,
            onboarding=self.onboarding,
            reading_followups=self.service,
        )


@pytest.mark.parametrize("remaining", [2, 1, 0])
async def test_reopen_saved_answer_from_full_reading_without_asking_again(
    monkeypatch: pytest.MonkeyPatch, remaining: int
) -> None:
    chat = ChatSession(monkeypatch)
    chat.service.inspect.return_value = ReadingFollowUpResultView(
        ReadingFollowUpStatus.COMPLETED, _ANSWER, remaining_questions=remaining
    )
    await chat.click(_START)
    if remaining:
        assert await chat.state.get_state() == ReadingFollowUpStates.waiting_for_question.state
    else:
        assert await chat.state.get_state() == ReadingUpdateStates.choosing.state
    data = _replay_button(chat.screen.await_args_list[-1].kwargs["reply_markup"])
    chat.service.inspect.reset_mock()
    await chat.click(data)
    chat.service.inspect.assert_awaited_once_with(_ANSWER.reading_id, _OWNER)
    chat.service.ask.assert_not_awaited()
    assert await chat.state.get_state() is None
    assert _ANSWER.answer in chat.artifact.await_args_list[-1].args[2]
    rows = chat.artifact.await_args_list[-1].kwargs["reply_markup"].inline_keyboard
    label = (
        f"Ещё вопрос · осталось {remaining}" if remaining else "Последний ответ или новый разбор"
    )
    assert [
        (b.text, b.callback_data) for row in rows for b in row if b.callback_data == _START
    ] == [(label, _START)]


async def test_third_answer_replays_after_telegram_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    chat = ChatSession(monkeypatch)
    saved = ReadingFollowUpResultView(ReadingFollowUpStatus.COMPLETED, _ANSWER)
    chat.service.ask.return_value = chat.service.inspect.return_value = saved
    chat.artifact.side_effect = TelegramNetworkError(
        method=SendMessage(chat_id=42, text="test"), message="interrupted"
    )
    await chat.state.update_data(reading_id=str(_ANSWER.reading_id))
    await handlers.ReadingFollowUpHandlers().receive_question(
        _message(),
        chat.state,
        chat.onboarding,
        chat.service,
        AsyncMock(subscriptions_enabled=False),
    )
    assert "сохранён" in chat.screen.await_args_list[-1].args[2]
    data = _replay_button(chat.screen.await_args_list[-1].kwargs["reply_markup"])
    chat.artifact.side_effect = None
    await chat.click(data)
    assert chat.artifact.await_count == 2
    assert _ANSWER.answer in chat.artifact.await_args_list[-1].args[2]
    chat.service.ask.assert_awaited_once_with(
        _ANSWER.reading_id,
        _OWNER,
        _ANSWER.question,
        include_session_context=False,
        expected_completed_at=None,
    )


async def test_old_foreign_and_expired_buttons_cannot_reveal_or_replace_an_answer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    chat = ChatSession(monkeypatch)
    first = ReadingFollowUpResultView(
        ReadingFollowUpStatus.COMPLETED, _ANSWER, remaining_questions=2
    )
    chat.service.inspect.return_value = first
    await chat.click(_START)
    data = _replay_button(chat.screen.await_args_list[-1].kwargs["reply_markup"])
    await chat.click(data, "group")
    await chat.click("rfu:show:invalid")
    await chat.click("rfu:show:🏺")
    await chat.click(data[:-1] + ("0" if data[-1] != "0" else "1"))
    second = replace(
        _ANSWER, answer="Другой ответ", completed_at=_ANSWER.completed_at + timedelta(seconds=1)
    )
    chat.service.inspect.return_value = replace(first, view=second, remaining_questions=1)
    await chat.click(data)
    for status in (
        ReadingFollowUpStatus.EXPIRED,
        ReadingFollowUpStatus.PROCESSING,
        ReadingFollowUpStatus.CORRUPTED_HISTORY,
        ReadingFollowUpStatus.NOT_ELIGIBLE,
    ):
        chat.service.inspect.return_value = ReadingFollowUpResultView(status)
        await chat.click(data)
    chat.artifact.assert_not_awaited()
    chat.service.ask.assert_not_awaited()
    assert await chat.state.get_state() == ReadingFollowUpStates.waiting_for_question.state


@pytest.mark.parametrize("char", ["Я", "&", "<", "🪐"])
async def test_long_answer_keeps_all_text_and_only_last_chunk_has_buttons(
    monkeypatch: pytest.MonkeyPatch, char: str
) -> None:
    chat = ChatSession(monkeypatch)
    view = replace(_ANSWER, question=char * 1000, answer=char * 2500, limitations=(char * 300,) * 3)
    await handlers._send(
        _message(),
        chat.state,
        ReadingFollowUpResultView(ReadingFollowUpStatus.COMPLETED, view),
        subscriptions_enabled=True,
    )
    chat.artifact.assert_awaited_once()
    chunks = [
        chat.artifact.await_args_list[-1].args[2],
        *(call.args[0] for call in chat.text.await_args_list),
    ]
    assert len(chunks) > 1
    assert all(len(chunk.encode("utf-16-le")) // 2 <= TELEGRAM_LIMIT for chunk in chunks)
    plain = "".join(unescape(chunk.replace("<b>", "").replace("</b>", "")) for chunk in chunks)
    assert plain.count(char) == 4400
    assert chat.artifact.await_args_list[-1].kwargs.get("reply_markup") is None
    assert all(not call.kwargs.get("reply_markup") for call in chat.text.await_args_list[:-1])
    assert chat.text.await_args_list[-1].kwargs["reply_markup"]


async def test_exhausted_session_leaves_no_question_pending_for_another_reading(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    chat = ChatSession(monkeypatch)
    other = uuid4()
    chat.service.inspect.return_value = ReadingFollowUpResultView(
        ReadingFollowUpStatus.READY, remaining_questions=3
    )
    await chat.click(f"rfu:ask:{other}")
    assert await chat.state.get_state() == ReadingFollowUpStates.waiting_for_question.state
    chat.service.inspect.return_value = ReadingFollowUpResultView(
        ReadingFollowUpStatus.COMPLETED, _ANSWER
    )
    await chat.click(_START)
    assert await chat.state.get_state() == ReadingUpdateStates.choosing.state
    pending = await chat.state.get_data()
    assert "reading_id" not in pending and pending["update_source"] == str(_ANSWER.reading_id)
    assert str(other) not in str(pending)
    await chat.click(_replay_button(chat.screen.await_args_list[-1].kwargs["reply_markup"]))
    chat.artifact.assert_awaited_once()
    chat.service.ask.assert_not_awaited()


async def test_partial_failure_keeps_story_navigation_on_replay(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    chat = ChatSession(monkeypatch)
    story_id = uuid4()
    view = replace(_ANSWER, question="В" * 1000, answer="А" * 2500, limitations=("О" * 300,) * 3)
    saved = ReadingFollowUpResultView(ReadingFollowUpStatus.COMPLETED, view, remaining_questions=1)
    chat.service.inspect.return_value = saved
    chat.text.side_effect = TelegramNetworkError(
        method=SendMessage(chat_id=42, text="test"), message="interrupted"
    )
    await handlers._send(
        _message(), chat.state, saved, subscriptions_enabled=False, story_id=story_id
    )
    data = _replay_button(chat.screen.await_args_list[-1].kwargs["reply_markup"])
    chat.text.side_effect = None
    await chat.click(data)
    assert chat.artifact.await_count == 2
    assert chat.artifact.await_args_list[0].args[2] == chat.artifact.await_args_list[1].args[2]
    rows = chat.text.await_args_list[-1].kwargs["reply_markup"].inline_keyboard
    callbacks = {button.callback_data for row in rows for button in row}
    assert {
        story_question_callback(story_id, view.reading_id),
        f"stories:open:{story_id}:0",
    } <= callbacks
    chat.service.ask.assert_not_awaited()


async def test_inactive_profile_cannot_open_saved_answer_or_start_a_question(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    chat = ChatSession(monkeypatch)
    chat.service.inspect.return_value = ReadingFollowUpResultView(
        ReadingFollowUpStatus.COMPLETED, _ANSWER, remaining_questions=2
    )
    await chat.click(_START)
    data = _replay_button(chat.screen.await_args_list[-1].kwargs["reply_markup"])
    chat.onboarding.current_user.return_value = SimpleNamespace(id=_OWNER, privacy_status="deleted")
    chat.service.inspect.reset_mock()
    chat.screen.reset_mock()
    await chat.click(data)
    await chat.click(_START)
    assert await chat.state.get_state() is None
    chat.service.inspect.assert_not_awaited()
    chat.service.ask.assert_not_awaited()
    chat.screen.assert_not_awaited()
    chat.artifact.assert_not_awaited()


@pytest.mark.parametrize("before_click", [True, False])
async def test_lapsed_consent_blocks_new_input_but_not_paid_replay(
    monkeypatch: pytest.MonkeyPatch, before_click: bool
) -> None:
    chat = ChatSession(monkeypatch)
    chat.service.inspect.return_value = ReadingFollowUpResultView(
        ReadingFollowUpStatus.COMPLETED, _ANSWER, remaining_questions=2
    )
    permission_screen = AsyncMock()
    monkeypatch.setattr(consent, "show_screen", permission_screen)
    chat.onboarding.analysis_allowed.return_value = True
    await chat.click(_START)
    replay = _replay_button(chat.screen.await_args_list[-1].kwargs["reply_markup"])
    chat.onboarding.analysis_allowed.return_value = False
    if before_click:
        await chat.click(_START)
    else:
        await handlers.ReadingFollowUpHandlers().receive_question(
            _message(), chat.state, chat.onboarding, chat.service, AsyncMock()
        )
    permission_screen.assert_awaited_once()
    assert await chat.state.get_state() == OnboardingStates.waiting_for_consent.state
    assert not await chat.state.get_data()
    chat.service.ask.assert_not_awaited()
    await chat.click(replay)
    chat.artifact.assert_not_awaited()
    assert await chat.state.get_state() == OnboardingStates.waiting_for_consent.state
    # Once the user leaves the form, rereading needs no new analysis consent.
    await chat.state.clear()
    await chat.click(replay)
    chat.service.ask.assert_not_awaited()
    assert _ANSWER.answer in chat.artifact.await_args_list[-1].args[2]


@pytest.mark.parametrize("displayed", [True, False])
async def test_failed_followup_prompt_cannot_arm_an_invisible_question(
    monkeypatch: pytest.MonkeyPatch, displayed: bool
) -> None:
    chat = ChatSession(monkeypatch)
    chat.router.callback_query.outer_middleware(FollowUpNavigationMiddleware())
    prior = {DISPLAYED_READING: str(_ANSWER.reading_id)} if displayed else {}
    await chat.state.set_data(prior)
    chat.service.inspect.return_value = ReadingFollowUpResultView(
        ReadingFollowUpStatus.READY, remaining_questions=3
    )
    chat.screen.side_effect = TelegramNetworkError(
        method=SendMessage(chat_id=42, text="test"), message="offline"
    )
    with pytest.raises(TelegramNetworkError):
        await chat.click(_START)
    assert await chat.state.get_state() is None
    assert await chat.state.get_data() == prior
    chat.service.ask.assert_not_awaited()
