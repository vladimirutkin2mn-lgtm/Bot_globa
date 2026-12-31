"""Only a real follow-up may use one of the three questions in a paid session."""

from dataclasses import replace
from datetime import timedelta
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from app.bot import home_question
from app.bot.love_intake import ACCOUNT_HINT
from app.bot.reading_followup_handlers import (
    CHANGED,
    PROCESSING,
    SESSION_EXHAUSTED,
    SESSION_EXPIRED,
    UNAVAILABLE,
)
from app.bot.reading_story_context import STORY_CONTINUATION_ID_KEY
from app.bot.states import ReadingFollowUpStates, ReadingUpdateStates
from app.services.reading_followup import ReadingFollowUpResultView, ReadingFollowUpStatus
from tests.test_followup_context_ui import _buttons, _saved
from tests.test_reading_followup_delivery import _ANSWER, _OWNER, _START, ChatSession, _message

_REMAINING = "Сколько осталось уточнений?"


async def _open(monkeypatch: pytest.MonkeyPatch, love: bool | None = False) -> ChatSession:
    chat = ChatSession(monkeypatch)
    monkeypatch.setattr(home_question, "show_screen", chat.screen)
    chat.service.inspect.return_value = replace(_saved(), is_love=bool(love))
    chat.service.ask.return_value = ReadingFollowUpResultView(ReadingFollowUpStatus.SUPERSEDED)
    await chat.click(_START)
    await chat.state.update_data({STORY_CONTINUATION_ID_KEY: str(uuid4())})
    await chat.click(_buttons(chat)["Учесть диалог"])
    if love is None:
        # Earlier releases saved the reading ID without an explicit practice marker.
        data = await chat.state.get_data()
        del data["love_followup"]
        await chat.state.set_data(data)
    chat.service.inspect.reset_mock()
    return chat


async def _send(chat: ChatSession, text: str) -> str:
    chat.screen.reset_mock()
    chat.text.reset_mock()
    await chat.router.propagate_event(
        "message",
        _message().model_copy(update={"text": text}),
        state=chat.state,
        raw_state=await chat.state.get_state(),
        onboarding=chat.onboarding,
        reading_followups=chat.service,
        billing_settings=AsyncMock(subscriptions_enabled=False),
    )
    if chat.text.await_count:
        return str(chat.text.await_args_list[-1].args[0])
    if chat.screen.await_count:
        return str(chat.screen.await_args_list[-1].args[2])
    return ""


@pytest.mark.parametrize("love", [True, False, None], ids=["love", "other", "legacy"])
@pytest.mark.parametrize(
    ("text", "hint"),
    [
        ("Почему не прошёл платёж?", ACCOUNT_HINT),
        ("Как оплатить?", ACCOUNT_HINT),
        ("Где оплатить сеанс?", ACCOUNT_HINT),
        ("Подписка активна?", ACCOUNT_HINT),
        ("Где мой купленный разбор?", ACCOUNT_HINT),
        ("Я уже оплатил, почему нет доступа?", ACCOUNT_HINT),
        ("Почему не пришла оплата?", ACCOUNT_HINT),
        ("Как купить ещё один разбор?", ACCOUNT_HINT),
        ("Где мой баланс?", ACCOUNT_HINT),
        ("Где взять чек за разбор?", ACCOUNT_HINT),
        ("Сколько сеансов осталось?", ACCOUNT_HINT),
        ("Привет!", "не потрачено"),
        ("ОК.", "не потрачено"),
        ("Спасибо", "не потрачено"),
        ("Спасибо за разбор", "не потрачено"),
        ("Спасибо, теперь понятно!", "не потрачено"),
        ("Ага, хорошо", "не потрачено"),
        ("Щас, минутку", "не потрачено"),
        ("А за уточнения отдельно платить надо?", ACCOUNT_HINT),
        ("Сколько стоит ещё один вопрос?", ACCOUNT_HINT),
        ("А это бесплатно или нужны звёзды?", ACCOUNT_HINT),
        ("Как отключить ежедневный гороскоп?", "Настройки"),
        ("Где можно найти мои прошлые разборы?", "Мои разборы"),
        ("Как отключить автопродление?", ACCOUNT_HINT),
        ("Я оплатил, но разбор не открылся", ACCOUNT_HINT),
        ("Как вернуть деньги за подписку?", ACCOUNT_HINT),
        ("Да", "не потрачено"),
        ("Нет", "не потрачено"),
        ("🙏", "не потрачено"),
    ],
)
async def test_service_or_acknowledgement_keeps_the_next_question(
    monkeypatch: pytest.MonkeyPatch, love: bool | None, text: str, hint: str
) -> None:
    chat = await _open(monkeypatch, love)
    before = await chat.state.get_data()
    assert before["include_session_context"] is True
    assert before["context_action"] and before[STORY_CONTINUATION_ID_KEY]
    reply = await _send(chat, text)
    chat.service.ask.assert_not_awaited()
    assert hint in reply and _ANSWER.answer not in reply
    assert await chat.state.get_state() == ReadingFollowUpStates.waiting_for_question.state
    assert await chat.state.get_data() == before
    await chat.click(before["context_action"])
    assert (await chat.state.get_data())["include_session_context"] is False


@pytest.mark.parametrize("remaining", [1, 2, 3])
@pytest.mark.parametrize(
    "text",
    [
        _REMAINING,
        "Сколько осталось вопросов в сеансе?",
        "Сколько осталось уточняющих вопросов?",
        "Можно спросить ещё?",
        "Можно ли ещё спросить?",
        "Можно ещё один вопрос?",
        "У меня есть ещё попытка?",
        "Что с моей попыткой?",
        "Сколько ещё можно уточнить?",
        "Сколько вопросов я ещё могу задать?",
        "А сколько раз ещё можно спросить?",
        "Сколько осталось?",
        "А сколько ещё вопросов осталось?",
    ],
)
async def test_question_count_is_read_without_spending_a_turn(
    monkeypatch: pytest.MonkeyPatch, remaining: int, text: str
) -> None:
    if remaining == 3:
        chat = ChatSession(monkeypatch)
        chat.service.inspect.return_value = ReadingFollowUpResultView(
            ReadingFollowUpStatus.READY, remaining_questions=remaining
        )
        await chat.click(_START)
        chat.service.inspect.reset_mock()
    else:
        chat = await _open(monkeypatch)
        chat.service.inspect.return_value = replace(_saved(), remaining_questions=remaining)
    before = await chat.state.get_data()
    reply = await _send(chat, text)
    chat.service.ask.assert_not_awaited()
    chat.service.inspect.assert_awaited_once_with(_ANSWER.reading_id, _OWNER)
    assert f"Осталось вопросов — {remaining}" in reply
    assert _ANSWER.answer not in reply
    assert await chat.state.get_data() == before


@pytest.mark.parametrize(
    ("current", "expected"),
    [
        (ReadingFollowUpResultView(ReadingFollowUpStatus.NOT_ELIGIBLE), UNAVAILABLE),
        (
            ReadingFollowUpResultView(ReadingFollowUpStatus.EXPIRED, remaining_questions=2),
            SESSION_EXPIRED,
        ),
        (
            ReadingFollowUpResultView(ReadingFollowUpStatus.PROCESSING, remaining_questions=2),
            PROCESSING,
        ),
        (replace(_saved(), remaining_questions=0), SESSION_EXHAUSTED),
        (replace(_saved(), view=replace(_ANSWER, reading_id=uuid4())), CHANGED),
        (
            replace(
                _saved(),
                view=replace(_ANSWER, completed_at=_ANSWER.completed_at + timedelta(seconds=1)),
            ),
            CHANGED,
        ),
    ],
)
async def test_unavailable_or_changed_session_cannot_report_the_old_count(
    monkeypatch: pytest.MonkeyPatch, current: ReadingFollowUpResultView, expected: str
) -> None:
    chat = await _open(monkeypatch)
    chat.service.inspect.return_value = current
    reply = await _send(chat, _REMAINING)
    chat.service.ask.assert_not_awaited()
    chat.service.inspect.assert_awaited_once_with(_ANSWER.reading_id, _OWNER)
    assert expected in reply and _ANSWER.answer not in reply
    assert "Осталось вопросов" not in reply
    if expected in (SESSION_EXHAUSTED, SESSION_EXPIRED):
        assert await chat.state.get_state() == ReadingUpdateStates.choosing.state
        assert (await chat.state.get_data())["update_source"] == str(_ANSWER.reading_id)
    else:
        assert await chat.state.get_state() is None
    assert "include_session_context" not in await chat.state.get_data()


@pytest.mark.parametrize(
    "text",
    [
        "А дальше?",
        "Он оставил меня без ответа, как поступить?",
        "Он просит удалить нашу переписку. Зачем ему это?",
        "Я попросила его никому не пересылать мои сообщения. Как теперь ему доверять?",
        "Спасибо, а если он опять начнёт меня игнорировать?",
        "Как мне обсудить с мужем, что с карты списали деньги?",
        "Нет, он ответил. Что изменилось?",
        "Стоит ли купить квартиру?",
        "Стоит ли мне сделать ещё одну попытку вернуть отношения?",
        "Как поднять цену за работу?",
        "Как мне оплатить учёбу дочери?",
        "Как оплатить квартиру, если стало меньше заказов?",
        "Потяну ли я платёж по ипотеке?",
        "Мой первый платёж за учёбу уже завтра, как настроиться?",
        "Спасибо, но как мне поговорить с женой?",
        "Как сохранить мой баланс между работой и личной жизнью?",
    ],
)
async def test_real_question_after_a_hint_uses_the_original_consent_once(
    monkeypatch: pytest.MonkeyPatch, text: str
) -> None:
    chat = await _open(monkeypatch)
    await _send(chat, "Спасибо!")
    chat.service.ask.assert_not_awaited()
    await _send(chat, text)
    chat.service.ask.assert_awaited_once_with(
        _ANSWER.reading_id,
        _OWNER,
        text,
        include_session_context=True,
        expected_completed_at=_ANSWER.completed_at,
    )
    assert await chat.state.get_state() is None
    assert not (await chat.state.get_data()).get("include_session_context")


@pytest.mark.parametrize(
    "text",
    [
        "Только по разбору",
        "Не учитывай диалог",
        "Не учитывай диалог. Что делать дальше?",
        "Без контекста. Как лучше поступить?",
        "Не используй историю",
        "Не учитывай наш прошлый диалог",
        "Я передумала, не учитывай диалог",
        "Ответь без контекста",
        "Не надо учитывать прошлый вопрос",
        "Не используй прошлые ответы",
        "Не учитывай мой прошлый вопрос. Где мой баланс?",
    ],
)
async def test_text_revokes_consent_and_invalidates_the_old_button(
    monkeypatch: pytest.MonkeyPatch, text: str
) -> None:
    chat = await _open(monkeypatch)
    before = await chat.state.get_data()
    assert before["include_session_context"] is True
    await _send(chat, text)
    chat.service.ask.assert_not_awaited()
    after = await chat.state.get_data()
    assert not after.get("include_session_context")
    assert after.get("context_action") != before["context_action"]
    for key in ("reading_id", "expected_completed_at", STORY_CONTINUATION_ID_KEY):
        assert after[key] == before[key]
    await chat.click(before["context_action"])
    assert await chat.state.get_state() == ReadingFollowUpStates.waiting_for_question.state
    assert await chat.state.get_data() == after
    chat.service.ask.assert_not_awaited()
    await _send(chat, "А дальше?")
    chat.service.ask.assert_awaited_once_with(
        _ANSWER.reading_id,
        _OWNER,
        "А дальше?",
        include_session_context=False,
        expected_completed_at=_ANSWER.completed_at,
    )


@pytest.mark.parametrize(
    "text",
    [
        "Отмена",
        "Удали переписку",
        "Удали аккаунт",
        "Забудь всё",
        "Как удалить мои данные?",
        "Удали прошлый вопрос",
        "Удали мой последний ответ",
        "Удали, пожалуйста, мою историю",
        "Отмени уточнение",
        "Я подумаю и вернусь попозже",
        "Ой, не туда написала",
        "Пока вопросов больше нет",
        "Сотри весь наш разговор",
        "Не отправляй наш диалог в ИИ",
        "Я не разрешаю передавать эту переписку нейросети",
        "Пожалуйста, никому не пересылай мои сообщения",
    ],
)
async def test_cancel_or_delete_request_abandons_the_turn_and_its_consent(
    monkeypatch: pytest.MonkeyPatch, text: str
) -> None:
    chat = await _open(monkeypatch)
    followup_keys = (await chat.state.get_data()).keys()
    await _send(chat, text)
    chat.service.ask.assert_not_awaited()
    assert await chat.state.get_state() is None
    assert followup_keys.isdisjoint(await chat.state.get_data())
