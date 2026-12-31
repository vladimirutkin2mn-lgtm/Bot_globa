"""Explicit, per-question use of the active dialogue from either private entry."""

import json
from dataclasses import replace
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from aiogram.types import CallbackQuery, InlineKeyboardMarkup

from app.bot import reading_followup_handlers as handlers
from app.bot import reading_story_continuation_handlers as stories
from app.bot.reading_story_context import story_question_callback
from app.bot.states import ReadingFollowUpStates, ReadingUpdateStates
from app.prompts.reading_followup import load_reading_followup_prompts
from app.services.reading_followup import ReadingFollowUpResultView, ReadingFollowUpStatus
from tests.test_reading_followup_delivery import (
    _ANSWER,
    _OWNER,
    _START,
    _USER,
    ChatSession,
    _message,
)
from tests.test_reading_story_continuation import _reading


def _saved() -> ReadingFollowUpResultView:
    return ReadingFollowUpResultView(
        ReadingFollowUpStatus.COMPLETED, _ANSWER, remaining_questions=2
    )


def _buttons(chat: ChatSession) -> dict[str, str]:
    keyboard: InlineKeyboardMarkup = chat.screen.await_args_list[-1].kwargs["reply_markup"]
    buttons = {
        b.text: b.callback_data for row in keyboard.inline_keyboard for b in row if b.callback_data
    }
    assert all(len(data.encode()) <= 64 for data in buttons.values())
    return buttons


async def _submit(chat: ChatSession) -> None:
    chat.service.ask.return_value = _saved()
    await handlers.ReadingFollowUpHandlers().receive_question(
        _message(),
        chat.state,
        chat.onboarding,
        chat.service,
        AsyncMock(subscriptions_enabled=False),
    )


@pytest.mark.parametrize("via_story", [False, True])
async def test_consent_is_per_question_and_scoped_to_this_reading(
    monkeypatch: pytest.MonkeyPatch,
    via_story: bool,
) -> None:
    chat = ChatSession(monkeypatch)
    chat.service.inspect.return_value = _saved()
    story = SimpleNamespace(id=uuid4(), title="Личная история", reading_ids=(_ANSWER.reading_id,))
    if via_story:
        store, history = AsyncMock(), AsyncMock()
        store.get.return_value = story
        history.ready_metadata.return_value = [
            replace(
                _reading(created_at=_ANSWER.completed_at),
                reading_id=_ANSWER.reading_id,
                status="full_ready",
            )
        ]
        await stories.continue_story(
            CallbackQuery(
                id="test",
                from_user=_USER,
                chat_instance="private",
                message=_message(),
                data=story_question_callback(story.id, _ANSWER.reading_id),
            ),
            chat.state,
            chat.onboarding,
            store,
            history,
            chat.service,
        )
    else:
        await chat.click(_START)
    initial = _buttons(chat)
    assert "Показать последний ответ" in initial
    choice = initial["Учесть диалог"]
    assert not (await chat.state.get_data()).get("include_session_context")
    await chat.click(choice)
    assert "Только по разбору" in _buttons(chat)
    state = await chat.state.get_data()
    assert state["include_session_context"] is True
    encoded = json.dumps(state, ensure_ascii=False)
    assert all(t not in encoded for t in (_ANSWER.question, _ANSWER.answer, story.title))
    if via_story:
        assert f"stories:open:{story.id}:0" in _buttons(chat).values()
    await _submit(chat)
    chat.service.ask.assert_awaited_once_with(
        _ANSWER.reading_id,
        _OWNER,
        _ANSWER.question,
        include_session_context=True,
        expected_completed_at=_ANSWER.completed_at,
    )
    assert await chat.state.get_state() is None
    assert not (await chat.state.get_data()).get("include_session_context")
    await chat.click(_START)
    await chat.click(choice)
    await _submit(chat)
    assert chat.service.ask.await_args.kwargs["include_session_context"] is False


async def test_context_can_be_revoked_and_cannot_be_reused_by_another_reading(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    chat = ChatSession(monkeypatch)
    chat.service.inspect.return_value = _saved()
    await chat.click(_START)
    consent = _buttons(chat)["Учесть диалог"]
    await chat.click(consent)
    await chat.click(_buttons(chat)["Только по разбору"])
    await _submit(chat)
    assert chat.service.ask.await_args.kwargs["include_session_context"] is False
    await chat.click(_START)
    stale = _buttons(chat)["Учесть диалог"]
    other = replace(_ANSWER, reading_id=uuid4())
    chat.service.inspect.return_value = replace(_saved(), view=other)
    await chat.click(f"rfu:ask:{other.reading_id}")
    await chat.click(stale)
    assert not (await chat.state.get_data()).get("include_session_context")
    assert await chat.state.get_state() == ReadingFollowUpStates.waiting_for_question.state


async def test_stale_or_expired_consent_is_rejected_before_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    chat = ChatSession(monkeypatch)
    chat.service.inspect.return_value = _saved()
    await chat.click(_START)
    stale = _buttons(chat)["Учесть диалог"]
    chat.service.inspect.return_value = replace(
        _saved(), view=replace(_ANSWER, completed_at=_ANSWER.completed_at + timedelta(seconds=1))
    )
    await chat.click(stale)
    assert await chat.state.get_state() is None
    chat.service.ask.assert_not_awaited()
    await chat.click(_START)
    expired = _buttons(chat)["Учесть диалог"]
    chat.service.inspect.return_value = ReadingFollowUpResultView(ReadingFollowUpStatus.EXPIRED)
    await chat.click(expired)
    assert await chat.state.get_state() == ReadingUpdateStates.choosing.state
    assert "include_session_context" not in await chat.state.get_data()
    assert "context_action" not in await chat.state.get_data()
    chat.service.ask.assert_not_awaited()


def test_v3_uses_json_fields_in_both_requests_and_keeps_legacy_templates() -> None:
    pack = load_reading_followup_prompts("reading_followup_v3")
    for version in ("reading_followup_v1", "reading_followup_v2"):
        assert load_reading_followup_prompts(version).system
    for template in (pack.request, pack.repair):
        assert "{session_context_json}" in template and "{question_json}" in template
        assert "{reading_json}" in template and "{allowed_reading_refs}" in template
    assert "{prior_output_json}" in pack.repair
    assert "reading_refs" in pack.system


async def test_love_rejection_preserves_the_chosen_dialogue_and_refreshes_the_toggle(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    chat = ChatSession(monkeypatch)
    chat.service.inspect.return_value = replace(_saved(), is_love=True)
    chat.service.ask.return_value = ReadingFollowUpResultView(
        ReadingFollowUpStatus.INVALID_QUESTION, is_love=True
    )
    await chat.click(_START)
    await chat.click(_buttons(chat)["Учесть диалог"])
    for _ in range(2):
        old = _buttons(chat)["Только по разбору"]
        await handlers.ReadingFollowUpHandlers().receive_question(
            _message().model_copy(update={"text": "Как мне ему написать?"}),
            chat.state,
            chat.onboarding,
            chat.service,
            AsyncMock(subscriptions_enabled=False),
        )
        assert chat.service.ask.await_args.kwargs["include_session_context"] is True
        assert chat.service.ask.await_args.kwargs["expected_completed_at"] == _ANSWER.completed_at
        assert _buttons(chat)["Только по разбору"] != old
        assert (await chat.state.get_data())["include_session_context"] is True
    await chat.click(_buttons(chat)["Только по разбору"])
    assert (await chat.state.get_data())["include_session_context"] is False
