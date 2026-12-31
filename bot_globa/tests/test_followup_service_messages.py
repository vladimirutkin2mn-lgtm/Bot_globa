"""The last paid question must survive account help and opting out of history."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.bot.love_intake import ACCOUNT_HINT
from app.services.reading_followup import ReadingFollowUpService
from app.services.sensitive_content import AESGCMSensitiveContentCipher
from tests.test_followup_context_ui import _buttons
from tests.test_followup_intake import _open, _send
from tests.test_reading_followup_delivery import ChatSession
from tests.test_reading_followup_postgres import (
    CIPHER_KEY,
    AnalyticsRecorder,
    SequenceLLM,
    answer_payload,
    paid_reading,
)
from tests.test_reading_update import UpdateChat


@pytest.mark.parametrize(
    "question",
    [
        "Как купить дополнительные сеансы?",
        "Как купить ещё вопросы?",
        "Можно докупить ещё одно уточнение?",
        "Где посмотреть остаток сеансов?",
        "Сколько стоит дополнительное уточнение?",
        "Это бесплатный вопрос?",
        "Где можно докупить ещё один разбор?",
        "Подскажите, сколько у меня ещё осталось оплаченных сеансов?",
        "Можно докупить пакет из пяти разборов?",
        "Где посмотреть число доступных сеансов?",
        "Как пополнить запас сеансов?",
        "Почему оплата не прошла? Я в это время была на сеансе у психолога",
        "Где купить сеанс за звёзды?",
        "Где в боте видно количество оставшихся сеансов?",
        "Мне нужны ещё сеансы, как их купить?",
        "Как оплатить дополнительные сеансы в Numa?",
        "Не хочу подписку, как купить один сеанс?",
        "А где тут покупают сеансы?",
        "Где найти кнопку покупки сеансов?",
        "Где посмотреть остаток сеансов? И стоит ли мне написать бывшему?",
    ],
)
async def test_account_help_preserves_question_and_choice(
    monkeypatch: pytest.MonkeyPatch, question: str
) -> None:
    chat = await _open(monkeypatch)
    before = await chat.state.get_data()
    assert ACCOUNT_HINT in await _send(chat, question)
    chat.service.ask.assert_not_awaited()
    assert await chat.state.get_data() == before


@pytest.mark.parametrize(
    "question",
    [
        "Не опирайся на прошлые сообщения",
        "Сколько стоит? Прошлые сообщения не используй",
        "Пожалуйста, не опирайтесь на нашу переписку. Что дальше?",
        "Не бери в расчёт предыдущие ответы",
        "Я же просила не учитывать прошлые сообщения",
        "Я передумала, пожалуйста, без прошлых сообщений",
        "Не опирайся больше на наш прошлый диалог",
        "Не опирайся, пожалуйста, на мои предыдущие сообщения.",
        "Ответь без моих предыдущих сообщений, пожалуйста.",
        "Прошу тебя не учитывать то, что я писал раньше.",
        "Он написал «хочу поговорить». Не учитывай прошлые сообщения.",
        "Не учитывай диалог. Вот ссылка https://example.org",
        "Не опирайся на прошлые сообщения. Он попросил не писать, как ответить?",
        "Я попросила его позвонить. Не используй наш диалог.",
        "Давай без истории чата, как быть дальше?",
    ],
)
async def test_refusal_revokes_the_old_toggle(
    monkeypatch: pytest.MonkeyPatch, question: str
) -> None:
    chat = await _open(monkeypatch)
    old = (await chat.state.get_data())["context_action"]
    await _send(chat, question)
    chat.service.ask.assert_not_awaited()
    await chat.click(old)
    await _send(chat, "Что можно сделать в этой ситуации?")
    chat.service.ask.assert_awaited_once()
    assert chat.service.ask.await_args.kwargs["include_session_context"] is False


@pytest.mark.parametrize(
    "question",
    [
        "Я попросила его не использовать нашу переписку в споре. Он обиделся. Как быть?",
        "Он попросил меня не опираться на прошлые сообщения. Что он имел в виду?",
        "Она осталась без ответа, как поддержать её?",
        "Он написал «не учитывай прошлые сообщения». Как мне ему ответить?",
        "«Не опирайся на прошлые сообщения», — сказала коллега. Она злится?",
        "Он попросил не использовать нашу переписку в споре. Как ответить?",
        "Почему он не хочет оплатить сеанс у нашего семейного психолога?",
        "Как понять, сколько сеансов у психолога мне ещё нужно?",
        "Как узнать остаток долга за сеансы массажа?",
        "Я хочу купить ещё один сеанс массажа, как объяснить это мужу?",
        "Он не хочет ходить на сеансы терапии. Что делать?",
        "Сколько вопросов задать ему на первой встрече?",
        "Как узнать, сколько вопросов осталось у него к моему проекту?",
    ],
)
async def test_personal_story_is_still_a_question(
    monkeypatch: pytest.MonkeyPatch, question: str
) -> None:
    chat = await _open(monkeypatch)
    await _send(chat, question)
    chat.service.ask.assert_awaited_once()
    assert chat.service.ask.await_args.kwargs["include_session_context"] is True


@pytest.mark.parametrize(
    "text",
    [
        "Сколько у меня осталось бесплатных уточнений?",
        "Сколько ещё включённых вопросов осталось?",
        "Сколько включённых вопросов ещё осталось?",
        "А сколько включённых вопросов у меня ещё осталось?",
        "Сколько осталось вопросов без доплаты?",
        "Сколько бесплатных вопросов ещё осталось в этом разборе?",
        "Сколько ещё могу задать бесплатных вопросов по этому разбору?",
        "Сколько бесплатных уточняющих вопросов осталось в этом сеансе?",
    ],
)
async def test_included_question_count_is_not_a_price_request(
    monkeypatch: pytest.MonkeyPatch, text: str
) -> None:
    chat = await _open(monkeypatch)
    before = await chat.state.get_data()
    reply = await _send(chat, text)
    chat.service.ask.assert_not_awaited()
    chat.service.inspect.assert_awaited_once()
    assert "Осталось вопросов — 2" in reply
    assert await chat.state.get_data() == before


@pytest.mark.postgres
async def test_one_remaining_turn_survives_help_and_context_refusal(
    payment_db: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch
) -> None:
    owner, reading = await paid_reading(payment_db)
    llm = SequenceLLM(answer_payload(), answer_payload(), answer_payload())
    service = ReadingFollowUpService(
        payment_db,
        AESGCMSensitiveContentCipher(CIPHER_KEY),
        llm,
        AnalyticsRecorder(),
        "fake",
        "fake-model",
        prompt_version="reading_followup_v3",
    )
    for question in ("Как начать разговор?", "Стоит ли позвонить утром?"):
        await service.ask(reading, owner, question)
    assert (await service.inspect(reading, owner)).remaining_questions == 1
    chat = ChatSession(monkeypatch)
    chat.onboarding.current_user.return_value = SimpleNamespace(id=owner, privacy_status="active")
    chat.service = AsyncMock(wraps=service)
    await chat.click(f"rfu:ask:{reading}")
    await chat.click(_buttons(chat)["Учесть диалог"])
    old = (await chat.state.get_data())["context_action"]
    for text in (
        "Где посмотреть остаток сеансов?",
        "Сколько у меня осталось бесплатных уточнений?",
        "Как купить дополнительные сеансы?",
        "Как купить ещё вопросы?",
        "Сколько ещё включённых вопросов осталось?",
        "Сколько осталось вопросов без доплаты?",
        "Не опирайся на прошлые сообщения",
    ):
        await _send(chat, text)
        assert (await service.inspect(reading, owner)).remaining_questions == 1
        assert llm.calls == 2
    await chat.click(old)
    await _send(chat, "Что проверить перед разговором?")
    assert llm.calls == 3
    assert (await service.inspect(reading, owner)).remaining_questions == 0
    prompt = llm.requests[-1].user_prompt
    assert "Что проверить перед разговором?" in prompt
    assert "Стоит ли позвонить утром?" not in prompt
    assert "Как начать разговор?" not in prompt
    assert "Разбор уже описывает этот паттерн" not in prompt


async def test_mixed_refusal_and_contact_also_revoke_the_new_reading_source(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    chat = UpdateChat(monkeypatch)
    await chat.choose((await chat.open_result())["Учесть прошлый вопрос"])
    await chat.submit(text="Не учитывай диалог. Вот ссылка https://example.org")
    chat.generate.assert_not_awaited()
    await chat.submit()
    chat.generate.assert_awaited_once()
    assert chat.generate.await_args_list[-1].kwargs["continuation_reading_id"] is None


async def test_repeated_privacy_request_is_not_reported_speech(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    chat = await _open(monkeypatch)
    await _send(chat, "Я просила не пересылать нашу переписку модели")
    chat.service.ask.assert_not_awaited()
    assert await chat.state.get_state() is None
    assert not await chat.state.get_data()
