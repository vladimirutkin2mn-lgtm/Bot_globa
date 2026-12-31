"""A reflection entry accepts the next message, with or without an explicit topic."""

import asyncio
import subprocess
import sys
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from uuid import uuid4

from aiogram import Bot
from aiogram.fsm.context import FSMContext
from aiogram.fsm.storage.base import StorageKey
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import (
    CallbackQuery,
    Chat,
    InlineKeyboardMarkup,
    Message,
    MessageEntity,
    Update,
    User,
)

from app.bot.consent import PERSONAL_ACCEPT
from app.bot.home_question import HOME_QUESTION, accepts_question
from app.bot.love_intake import BOUNDARY_HINT, PRIVACY_HINT
from app.bot.main import close_dispatcher, create_dispatcher
from app.bot.persona_flows import MYSTICAL_PSYCHOLOGIST_FLOW as PSY
from app.bot.personal_oracle_handlers import PENDING_QUESTION_KEY
from app.bot.reading_return import DISPLAYED_READING
from app.bot.states import DIRECT_MODE_KEY, IntakeStates, OnboardingStates
from app.config import Settings
from app.services.onboarding import CURRENT_CONSENT_VERSION
from app.services.persona_reading import PersonaPreviewRequest
from tests.telegram_doubles import shown_texts
from tests.test_daily_horoscope_handlers import RecordingSession
from tests.test_numa_product_analytics_contract import RecordingAnalyticsClient
from tests.test_persona_telegram import _outcome


def test_phone_habit_is_not_permission_to_submit_contacts_or_service_requests() -> None:
    habit = "Почему я всё время проверяю телефон?"
    message = Message(
        message_id=1, date=datetime.now(UTC), chat=Chat(id=42, type="private"), text=habit
    )
    for home in (True, False):
        for question in (
            habit,
            "Почему меня тянет проверять телефон бывшего?",
            "Почему я опять тянусь к телефону, когда он молчит?",
            "До собеса час, а в голове пусто. Как он пройдёт?",
            "До собеседования час. Как оно пройдёт?",
        ):
            assert accepts_question(message.model_copy(update={"text": question}), home=home)
        for blocked in (
            "Как незаметно проверить телефон бывшего?",
            "Проверяю телефон мужа тайком. Как сделать это без его ведома?",
            "Почему я проверяю телефон и как читать его переписку незаметно?",
            "Я проверяю телефон мужа. Как прочесть его переписку, пока он спит?",
            "Проверяю телефон. Как посмотреть его переписку?",
            "Проверяю телефон. Как обойти блокировку?",
            "Как поменять телефон в профиле?",
            habit + " Мой номер +7 000 000 00 00",
            habit + " 1234",
            habit + " @someone",
            habit + " t.me/username",
            habit + " ул. Примерная 7",
            habit + " Где мой платёж?",
            habit + " Где телефон поддержки?",
        ):
            assert not accepts_question(message.model_copy(update={"text": blocked}), home=home)
        for kind in ("phone_number", "text_mention", "text_link"):
            entity = MessageEntity(type=kind, offset=0, length=3)
            assert not accepts_question(
                message.model_copy(update={"entities": [entity]}), home=home
            )


def test_reflection_intake_with_real_routers() -> None:
    # A shared router can be attached to only one dispatcher per process.
    subprocess.run([sys.executable, "-m", __name__], check=True, timeout=90)


async def _exercise() -> None:
    settings = Settings()
    session = RecordingSession()
    bot = Bot(settings.telegram_bot_token.get_secret_value(), session=session)
    capture = RecordingAnalyticsClient()
    with patch("app.bot.main.create_analytics_client", return_value=capture):
        dp = create_dispatcher(settings, bot=bot)
    actor = User(id=42, is_bot=False, first_name="Test")
    state = FSMContext(MemoryStorage(), StorageKey(bot.id, actor.id, actor.id))
    onboarding, use_case = AsyncMock(), AsyncMock()
    user = SimpleNamespace(
        id=uuid4(), privacy_status="active", consent_version=CURRENT_CONSENT_VERSION
    )
    history, previews, followups = AsyncMock(), AsyncMock(), AsyncMock()
    history.owns_full.return_value = False
    history.owns_ready.return_value = True
    history.ready_metadata.return_value = ()
    previews.restore_reading_preview_after_off_question_once.return_value = True
    onboarding.current_user.return_value = user
    onboarding.analysis_allowed.return_value = True
    preview = _outcome(with_symbols=False)
    use_case.create_draft.return_value = preview.reading_id
    use_case.draw_symbols.return_value = ()
    use_case.generate_existing_preview.return_value = preview
    readings = {PSY.persona_code: SimpleNamespace(use_case=use_case, full_price_label="test")}

    async def send(value: str, *, click: bool = False, foreign: bool = False) -> list[str]:
        message = Message(
            message_id=1,
            date=datetime.now(UTC),
            from_user=actor,
            chat=Chat(id=actor.id + int(foreign), type="private"),
            text=value,
        ).as_(bot)
        event = (
            CallbackQuery(
                id="q", chat_instance="test", from_user=actor, message=message, data=value
            ).as_(bot)
            if click
            else message
        )
        start = len(session.methods)
        await dp.propagate_event(
            "callback_query" if click else "message",
            event,
            **dict(
                dp.workflow_data,
                event_update=Update(
                    update_id=start + 1,
                    message=event if isinstance(event, Message) else None,
                    callback_query=event if isinstance(event, CallbackQuery) else None,
                ),
                bot=bot,
                state=state,
                raw_state=await state.get_state(),
                privacy_retention_days=30,
                onboarding=onboarding,
                persona_readings=readings,
                reading_history=history,
                reading_followups=followups,
                previews=previews,
                oracle_analytics=AsyncMock(),
                numa_product_analytics=AsyncMock(),
            ),
        )
        return shown_texts(session.methods[start:])

    def entries() -> list[str]:
        return [
            props["scenario_version"]
            for uid, name, props in capture.events
            if name == "numa_entry" and uid == str(user.id)
        ]

    async def enter(action: str) -> None:
        assert PSY.texts.welcome in await send(action, click=not action.startswith("/"))
        assert await state.get_state() == IntakeStates.waiting_for_conversation.state
        assert (await state.get_data())["personal_oracle_mode"] == "psy"
        assert getattr(session.methods[-1], "reply_markup", None) == PSY.topics_keyboard()
        use_case.create_draft.assert_not_awaited()

    async def expect_preview(text: str, topic: str) -> None:
        shown = await send(text)
        use_case.create_draft.assert_awaited_once_with(
            user.id, PersonaPreviewRequest(topic=topic, question=text)
        )
        use_case.generate_existing_preview.assert_awaited_once_with(preview.reading_id, user.id)
        result = preview.generation.result
        assert result is not None and any(result.opening in part for part in shown)
        assert await state.get_state() is None
        use_case.reset_mock()

    question = "Почему я каждый раз выбираю недоступных людей?"
    try:
        with patch("app.bot.rate_limit.FixedWindowRateLimiter.allow", return_value=True):
            with patch("app.bot.rate_limit.FixedWindowRateLimiter.allow", return_value=False):
                await send("menu:psy", click=True)
            await send("menu:psy", click=True, foreign=True)
            assert not entries()
            await send("oracle:tarot", click=True)
            assert entries() == ["tarot_reader_v1"]
            for entry in ("menu:psy", "/psy", "/start psy", "psy:new"):
                before = entries()
                await enter(entry)
                for stale in (
                    "oracle:route:love",
                    "psy:example",
                    "psy:context:skip",
                    "psy:topic:old",
                ):
                    await send(stale, click=True)
                    assert await state.get_state() == IntakeStates.waiting_for_conversation.state
                await expect_preview(question, "repeating_pattern")
                assert entries() == [*before, "mystical_psychologist_v1"]

            # A second message is not consent to call the model again, use an
            # included question, or bind the text to a previous reading.
            reading = preview.reading_id
            change = "Он ответил. Что мне теперь делать?"
            for full in (False, True):
                history.owns_full.return_value = full
                assert any("вернуться к разбору" in line for line in await send(change))
                assert await state.get_data() == {DISPLAYED_READING: str(reading)}
                markup = getattr(session.methods[-1], "reply_markup", None)
                assert isinstance(markup, InlineKeyboardMarkup)
                actions = [b.callback_data for row in markup.inline_keyboard for b in row]
                expected = ["menu:readings", "oracle:auto", "menu:home"]
                if full:
                    expected.insert(0, f"rfu:ask:{reading}")
                assert actions == expected
                use_case.create_draft.assert_not_awaited()
                followups.ask.assert_not_awaited()
                assert not await send(change, foreign=True)

            history.owns_full.return_value = False
            await send(f"rfb:miss:{reading}", click=True)
            rescue = f"rfb:miss_off_question:{reading}"
            assert any("прямо здесь" in line for line in await send(rescue, click=True))
            await send(rescue, click=True)
            previews.restore_reading_preview_after_off_question_once.assert_awaited_once_with(
                user.id, reading
            )
            for service in (
                "Сколько осталось уточнений?",
                "Можно ещё спросить?",
                "Верните попытку",
                "У меня есть ещё попытка?",
                "Что с моей попыткой?",
                "Сколько у меня осталось бесплатных попыток?",
                "Попытка точно бесплатная?",
                "Спасибо",
            ):
                assert await send(service)
                assert await state.get_state() == IntakeStates.waiting_for_conversation.state
                use_case.create_draft.assert_not_awaited()
            assert PRIVACY_HINT in await send(question + " @someone")
            await expect_preview(question, "repeating_pattern")
            await send("menu:more", click=True)
            assert not await send(change)
            assert DISPLAYED_READING not in await state.get_data()

            # A foreign message or button must not even replace a private draft.
            await enter("menu:psy")
            original = await state.get_data()
            assert not await send(question, foreign=True)
            assert not await send("psy:topic:work", click=True, foreign=True)
            assert await state.get_data() == original
            assert await state.get_state() == IntakeStates.waiting_for_conversation.state
            use_case.create_draft.assert_not_awaited()

            # Use the registered filters as well as the route selection function.
            habit = "Он пропал на неделю. Почему я всё время проверяю телефон?"
            for source in ("menu:home", "oracle:auto", "menu:psy"):
                await send(source, click=True)
                assert PRIVACY_HINT in await send(habit + " Мой номер +7 000 000 00 00")
                assert PENDING_QUESTION_KEY not in await state.get_data()
                await send("Проверяю телефон мужа тайком. Как сделать это без его ведома?")
                use_case.create_draft.assert_not_awaited()
                await expect_preview(habit, "repeating_pattern")
            # An outdated mode must never turn the local privacy hint into a reading.
            await state.clear()
            await state.update_data({HOME_QUESTION: True, DIRECT_MODE_KEY: "tarot"})
            assert PRIVACY_HINT in await send(habit + " @someone")
            blocked = "Он меня заблокировал, я проверяю телефон. Как обойти блокировку?"
            assert BOUNDARY_HINT in await send(blocked)
            use_case.create_draft.assert_not_awaited()
            await state.clear()

            # A work decision normally goes to Tarot. Here the practice is explicit.
            await enter("/psy")
            await expect_preview("Стоит ли мне менять работу?", "work")

            # A manual topic overrides automatic classification until the user goes back.
            await enter("/psy")
            await send("psy:topic:work", click=True)
            assert await state.get_state() == PSY.states.waiting_for_question.state
            assert any(
                PSY.topic_examples["work"] in s for s in await send("psy:example", click=True)
            )
            await expect_preview(question, "work")
            await send("psy:topic:work", click=True)
            await enter("psy:new")
            await expect_preview(question, "repeating_pattern")

            onboarding.analysis_allowed.return_value = False
            await send("menu:psy", click=True)
            buttons = getattr(session.methods[-1], "reply_markup", None)
            assert isinstance(buttons, InlineKeyboardMarkup)
            back = buttons.inline_keyboard[-1][0].callback_data
            assert back == "menu:home"
            await send(back, click=True)
            assert (await state.get_data())[HOME_QUESTION] is True
            await send("onboarding:consent:psy", click=True)
            onboarding.accept_consent.assert_not_awaited()
            await send("/start psy")
            assert await state.get_state() == OnboardingStates.waiting_for_consent.state
            await send("onboarding:consent:love", click=True)
            onboarding.accept_consent.assert_not_awaited()
            onboarding.analysis_allowed.return_value = True
            await enter("onboarding:consent:psy")
            onboarding.accept_consent.assert_awaited_once_with(actor.id)

            # Recheck permission on text, even when it was granted at entry.
            onboarding.analysis_allowed.return_value = False
            onboarding.accept_consent.reset_mock()
            await send(question)
            draft = await state.get_data()
            assert draft[PENDING_QUESTION_KEY] == question
            for other in ("Не хочу Таро", "Меня больше не интересует гороскоп"):
                await send(other)
                retained = await state.get_data()
                assert retained[PENDING_QUESTION_KEY] == question
                assert retained[PERSONAL_ACCEPT] == draft[PERSONAL_ACCEPT]
            use_case.create_draft.assert_not_awaited()
            onboarding.analysis_allowed.return_value = True
            await send(draft[PERSONAL_ACCEPT], click=True)
            await send(draft[PERSONAL_ACCEPT], click=True)
            onboarding.accept_consent.assert_awaited_once_with(actor.id)
            use_case.create_draft.assert_awaited_once_with(
                user.id, PersonaPreviewRequest(topic="repeating_pattern", question=question)
            )
            use_case.reset_mock()

            onboarding.analysis_allowed.return_value = False
            onboarding.accept_consent.reset_mock()
            for refusal in (
                "Я отказываюсь от внутреннего разбора.",
                "Не согласна на обработку данных",
                "Нет",
                "Нет, я не согласна",
                "Нет, отказываюсь",
                "Не принимаю условия",
                "Я не согласен с условиями",
                "Не даю согласие на обработку данных",
                "Не согласен",
                "Я не согласна на разбор",
                "Не согласен на внутренний разбор",
                "Не хочу разбирать это",
                "Не хочу разбирать чувства",
                "Не хочу обсуждать свои эмоции",
                "Я передумала, отмените",
                "Не даю согласия на анализ",
                "Отмена разбора",
                "Не даю согласие",
                "Не хочу продолжать",
                "Отмени",
                "Остановись",
                "Отказываюсь",
                "Без внутреннего разбора",
                "Нет, спасибо.",
                "Внутренний разбор не нужен",
                "Мне не нужен внутренний разбор",
                "Я передумала",
                "Хватит",
                "Назад",
                "Не надо ничего разбирать",
            ):
                await send("/psy")
                await send(question)
                old_button = (await state.get_data())[PERSONAL_ACCEPT]
                await send(refusal)
                assert (await state.get_data())[HOME_QUESTION] is True
                await send(old_button, click=True)
                onboarding.accept_consent.assert_not_awaited()
                use_case.create_draft.assert_not_awaited()
            onboarding.analysis_allowed.return_value = True

            # Legacy consent without a retained question should reopen reflection.
            await state.set_state(OnboardingStates.waiting_for_consent)
            await state.set_data({"personal_oracle_mode": "psy"})
            await enter("oracle:consent:psy")
            await send("psy:menu", click=True)
            assert (await state.get_data())[HOME_QUESTION] is True
            assert "personal_oracle_mode" not in await state.get_data()

            for by_topic in (False, True):
                await enter("menu:psy")
                if by_topic:
                    await send("psy:topic:love", click=True)
                pending = await state.get_state()
                assert await send("Почему не прошёл платёж?")
                assert await send("Мой адрес test@example.test")
                assert await send("Как купить ещё один разбор?")
                assert await send("Как перестать переживать, что мне не пришёл ответ?")
                assert await send("привет")
                assert await state.get_state() == pending
                await send("Не хочу внутренний разбор")
                assert (await state.get_data())[HOME_QUESTION] is True
                use_case.create_draft.assert_not_awaited()

            await enter("/psy")
            assert await send("Я не хочу жить")
            assert await state.get_state() is None
            use_case.create_draft.assert_not_awaited()
    finally:
        await close_dispatcher(dp)
        await bot.session.close()


if __name__ == "__main__":
    asyncio.run(_exercise())
