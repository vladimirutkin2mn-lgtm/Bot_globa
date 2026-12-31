"""A delayed Telegram interaction cannot silently change the question or spend a session."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from aiogram.exceptions import TelegramNetworkError
from aiogram.fsm.state import State
from aiogram.methods import SendMessage

from app.bot import reading_followup_handlers as handlers
from app.bot import reading_update as ui
from app.bot.followup_navigation import FollowUpNavigationMiddleware
from app.bot.horoscope_flow import HOROSCOPE_FLOW
from app.bot.persona_flow import ReadingFlow
from app.bot.persona_flows import MVP_READING_FLOWS
from app.bot.states import (
    OnboardingStates,
    ReadingFollowUpStates,
    ReadingUpdateStates,
    TarotStates,
)
from app.bot.texts import MEMORY_CONSENT_OFFER
from app.services.reading_followup import ReadingFollowUpResultView, ReadingFollowUpStatus
from tests.test_followup_context_ui import _buttons, _saved
from tests.test_reading_followup_delivery import _ANSWER, _OWNER, _START, _message
from tests.test_reading_update import UpdateChat

_UNTIL = datetime(2027, 1, 1, 21, 45, tzinfo=UTC)
_ACTIVE = replace(_saved(), session_expires_at=_UNTIL)
_EXPIRED = ReadingFollowUpResultView(ReadingFollowUpStatus.EXPIRED, remaining_questions=2)


async def _press(chat: UpdateChat, action: str) -> None:
    callback = chat.query(action)

    async def route(*_args: object) -> None:
        if action.startswith(ui.UPDATE_PREFIX):
            await chat.choose(action)
        else:
            await chat.router.propagate_event(
                "callback_query",
                callback,
                state=chat.state,
                onboarding=chat.onboarding,
                reading_followups=chat.service,
                reading_service=chat.readings,
                reading_history=chat.history,
            )

    await FollowUpNavigationMiddleware()(
        route, callback, {"state": chat.state, "raw_state": await chat.state.get_state()}
    )


@pytest.mark.parametrize("expired", [False, True])
async def test_cancel_uses_original_deadline_and_never_arms_another_form(
    monkeypatch: pytest.MonkeyPatch, expired: bool
) -> None:
    chat = UpdateChat(monkeypatch)
    chat.service.inspect.return_value = _ACTIVE
    chat.history.ready_metadata.return_value = (replace(chat.item, reading_id=_ANSWER.reading_id),)
    await _press(chat, _START)
    action = _buttons(chat)["Отмена"]
    await _press(chat, _buttons(chat)["Учесть диалог"])
    current = _buttons(chat)["Отмена"]
    assert current != action and current.startswith("rfu:cancel:")
    draft = await chat.state.get_data()
    assert draft["include_session_context"] is True
    await _press(chat, action)
    await chat.click(current, chat_type="group")
    assert await chat.state.get_data() == draft
    chat.service.inspect.return_value = _EXPIRED if expired else _ACTIVE
    await _press(chat, current)
    text = chat.screen.await_args_list[-1].args[2]
    assert "Ввод отменён" in text and "приостановлен" not in text
    if expired:
        assert handlers.SESSION_EXPIRED in text
        assert _buttons(chat)["Перечитать разбор"] == f"tarot:history:open:{_ANSWER.reading_id}"
        assert _buttons(chat)["Продолжить в новом разборе"] == _START
    else:
        assert "до 02.01 00:45 МСК" in text and "Осталось вопросов — 2" in text
        assert _buttons(chat)["Вернуться к уточнениям"] == _START
    await _press(chat, current)
    assert await chat.state.get_state() is None and not await chat.state.get_data()
    chat.service.ask.assert_not_awaited()
    chat.generate.assert_not_awaited()


@pytest.mark.parametrize(
    "form",
    [
        TarotStates.waiting_for_question,
        OnboardingStates.waiting_for_consent,
        ReadingFollowUpStates.waiting_for_question,
        ReadingUpdateStates.choosing,
        ReadingUpdateStates.waiting_for_change,
    ],
)
async def test_old_buttons_cannot_close_replacement_form(
    monkeypatch: pytest.MonkeyPatch, form: State
) -> None:
    chat = UpdateChat(monkeypatch)
    choice = (await chat.open_result())["Учесть прошлый вопрос"]
    chat.service.inspect.return_value = _ACTIVE
    await _press(chat, _START)
    buttons = _buttons(chat)
    await _press(chat, _START)
    await chat.state.set_state(form)
    await chat.state.update_data({ui.UPDATE_SOURCE: str(chat.item.reading_id), "topic": "decision"})
    draft = await chat.state.get_data()
    chat.service.inspect.return_value = _EXPIRED
    for action in (
        "rfu:cancel",
        buttons["Отмена"],
        buttons["Учесть диалог"],
        choice,
        buttons["Показать последний ответ"],
    ):
        await _press(chat, action)
        assert await chat.state.get_state() == form.state
        assert await chat.state.get_data() == draft
    chat.service.ask.assert_not_awaited()
    chat.generate.assert_not_awaited()


@pytest.mark.parametrize("phase", ["typing", "during", "lost_slot", "toggle"])
async def test_ended_during_input_requires_an_explicit_new_choice(
    monkeypatch: pytest.MonkeyPatch, phase: str
) -> None:
    chat = UpdateChat(monkeypatch)
    until = datetime.now(UTC) + timedelta(minutes=-1 if phase == "typing" else 5)
    chat.service.inspect.return_value = replace(_ACTIVE, session_expires_at=until)
    await _press(chat, _START)
    chat.service.inspect.return_value = _EXPIRED
    chat.service.ask.return_value = (
        replace(_ACTIVE, remaining_questions=0, idempotent=True)
        if phase == "lost_slot"
        else _EXPIRED
    )
    toggle = _buttons(chat)["Учесть диалог"]
    chat.screen.reset_mock()
    if phase == "toggle":
        await _press(chat, toggle)
    else:
        await handlers.ReadingFollowUpHandlers().receive_question(
            _message(),
            chat.state,
            chat.onboarding,
            chat.service,
            AsyncMock(subscriptions_enabled=False),
            reading_service=chat.readings,
            reading_history=chat.history,
        )
    if phase in ("typing", "toggle"):
        chat.service.ask.assert_not_awaited()
        chat.screen.assert_awaited_once()
    else:
        chat.service.ask.assert_awaited_once()
    text = chat.screen.await_args_list[-1].args[2]
    assert "1 сеанс" in text and "после подтверждения" in text
    assert "15 минут" in text
    assert "Учесть прошлый вопрос" in _buttons(chat)
    assert ("Показать последний ответ" in _buttons(chat)) == (phase == "lost_slot")
    if phase != "toggle":
        assert "отправьте текст ещё раз" in text
    assert _ANSWER.answer not in text and _ANSWER.question not in str(await chat.state.get_data())
    assert await chat.state.get_state() == ReadingUpdateStates.choosing.state
    chat.generate.assert_not_awaited()
    chat.artifact.assert_not_awaited()


@pytest.mark.parametrize("flow", [*MVP_READING_FLOWS, HOROSCOPE_FLOW], ids=lambda f: f.namespace)
async def test_reread_uses_only_owners_exact_full_history_route(
    monkeypatch: pytest.MonkeyPatch, flow: ReadingFlow
) -> None:
    chat = UpdateChat(monkeypatch)
    rid = chat.item.reading_id
    chat.history.ready_metadata.return_value = (replace(chat.item, persona_code=flow.persona_code),)
    chat.readings.can_continue_from.return_value = False
    await _press(chat, f"rfu:ask:{rid}")
    chat.history.ready_metadata.assert_awaited_once_with(_OWNER, (rid,))
    buttons = _buttons(chat)
    assert "15 минут" in chat.screen.await_args_list[-1].args[2]
    assert buttons["Перечитать разбор"] == f"{flow.namespace}:history:open:{rid}"
    assert "Учесть прошлый вопрос" not in buttons and "Начать без прошлого вопроса" in buttons
    for row in (replace(chat.item, reading_id=uuid4()), replace(chat.item, status="preview_ready")):
        chat.history.ready_metadata.return_value = (row,)
        await _press(chat, f"rfu:ask:{rid}")
        assert "Перечитать разбор" not in _buttons(chat)
    chat.service.ask.assert_not_awaited()
    chat.generate.assert_not_awaited()


@pytest.mark.parametrize("stage", ["choice", "input"])
async def test_undelivered_update_prompt_never_arms_new_input(
    monkeypatch: pytest.MonkeyPatch, stage: str
) -> None:
    chat = UpdateChat(monkeypatch)
    action = (await chat.open_result())["Учесть прошлый вопрос"]
    chat.screen.side_effect = TelegramNetworkError(
        method=SendMessage(chat_id=42, text="test"), message="offline"
    )
    with pytest.raises(TelegramNetworkError):
        if stage == "choice":
            await chat.open_result()
        else:
            await chat.choose(action)
    assert await chat.state.get_state() is None and not await chat.state.get_data()
    chat.generate.assert_not_awaited()


def test_memory_offer_does_not_promise_saving_this_story() -> None:
    assert "включать память не нужно" in MEMORY_CONSENT_OFFER
    assert "С вашего согласия" in MEMORY_CONSENT_OFFER
    assert "может не попасть в память" in MEMORY_CONSENT_OFFER


async def test_new_reading_timeout_or_missing_source_does_not_shorten_paid_replay(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    chat = UpdateChat(monkeypatch)
    chat.readings.can_continue_from.side_effect = RuntimeError("private source error")
    chat.service.inspect.return_value = replace(_ACTIVE, remaining_questions=0)
    await _press(chat, _START)
    buttons = _buttons(chat)
    assert "Учесть прошлый вопрос" not in buttons
    assert "private source error" not in chat.screen.await_args_list[-1].args[2]
    await chat.state.update_data({ui.UPDATE_DEADLINE: 0})
    assert ui.update_source(await chat.state.get_data()) is None
    await _press(chat, buttons["Показать последний ответ"])
    assert _ANSWER.answer in chat.artifact.await_args_list[-1].args[2]
    assert "02.01 00:45 МСК" in chat.artifact.await_args_list[-1].args[2]
    assert await chat.state.get_state() is None
    chat.service.ask.assert_not_awaited()
    chat.generate.assert_not_awaited()


async def test_failed_delivery_names_deadline_and_replacement_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    chat = UpdateChat(monkeypatch)
    chat.artifact.side_effect = TelegramNetworkError(
        method=SendMessage(chat_id=42, text="test"), message="offline"
    )
    await handlers._send(_message(), chat.state, _ACTIVE, subscriptions_enabled=False)
    text = chat.screen.await_args_list[-1].args[2]
    assert "пока это последний ответ" in text and "до 02.01 00:45 МСК" in text
    assert "Показать последний ответ" in _buttons(chat)
