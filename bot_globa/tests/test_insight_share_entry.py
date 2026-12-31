"""Run the real private routers in isolation without contacting Telegram or the model."""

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
from aiogram.types import CallbackQuery, Chat, Message, User

from app.bot import texts
from app.bot.home_question import accepts_question
from app.bot.main import close_dispatcher, create_dispatcher
from app.bot.persona_handlers import PersonaReadingHandlers
from app.bot.personal_oracle_handlers import PENDING_QUESTION_KEY
from app.bot.reading_share_handlers import SHARE_LANDING
from app.bot.states import (
    HoroscopeStates,
    IntakeStates,
    LoveOracleStates,
    MysticalPsychologistStates,
    OnboardingStates,
    TarotStates,
)
from app.config import Settings
from app.providers.numa_product_analytics import ProductFunnelEvent, ProductSource
from app.services.onboarding import OnboardingStep
from tests.telegram_doubles import shown_texts
from tests.test_daily_horoscope_handlers import RecordingSession


def test_shared_insight_enters_question_intake_before_existing_drafts() -> None:
    # Dispatcher construction attaches the shared routers to a single parent.
    subprocess.run([sys.executable, "-m", __name__], check=True, timeout=90)


def test_personal_questions_with_polite_or_financial_context() -> None:
    for text in (
        "Он не пришёл на свидание",
        "Спасибо, стоит ли менять работу?",
        "Я работаю в банке, стоит ли увольняться?",
        "Карта рождения что это значит для меня?",
        "Что говорит моя карта рождения о талантах?",
        "Хочу личный гороскоп, что посоветуешь? Спасибо.",
        "Как сложится поездка на юг?",
        "В чём сейчас моя точка опоры?",
        "Она стала холодной и перестала писать",
        "Я сам саботирую попытки начать заново",
        "Как нам договориться о переезде?",
        "Над чем мне стоит подумать в выходные?",
        "Разложи на картах, пожалуйста",
        "Почему я стесняюсь просить о помощи?",
        "Как найти баланс работы и отдыха?",
        "Муж постоянно сидит в телефоне и не замечает меня",
        "Я хочу обсудить оплату труда с начальником. Как мне начать?",
        "Стоит ли идти на бесплатные курсы рисования?",
        "Где найти клиентов для моей студии?",
        "Хочу купить квартиру. Стоит ли смотреть второй вариант?",
        "Не хочу Таро, хочу личный гороскоп на месяц",
        "Я запуталась совсем",
        "Публиковать ли мои стихи?",
        "Получится ли открыть своё дело?",
        "Почему я повторяю одну и ту же ошибку?",
        "Что звёзды говорят о моей поездке?",
        "У нас снова одна и та же история. Как выйти из неё?",
    ):
        message = Message(
            message_id=1, date=datetime.now(UTC), chat=Chat(id=42, type="private"), text=text
        )
        assert accepts_question(message, home=True)
        assert accepts_question(message, home=False)


async def _exercise() -> None:
    settings = Settings()
    session = RecordingSession()
    bot = Bot(settings.telegram_bot_token.get_secret_value(), session=session)
    dp = create_dispatcher(settings, bot=bot)
    actor = User(id=42, is_bot=False, first_name="Test")
    state = FSMContext(MemoryStorage(), StorageKey(bot.id, actor.id, actor.id))
    recipient = SimpleNamespace(id=uuid4())
    onboarding, analytics, generate = AsyncMock(), AsyncMock(), AsyncMock()
    onboarding.current_user.return_value = recipient
    onboarding.start.return_value = recipient, OnboardingStep.CONSENT
    onboarding.analysis_allowed.return_value = False
    question = "Как решиться на смену работы?"

    async def send(text: str, *, click: bool = False, kind: str = "private") -> list[str]:
        message = Message(
            message_id=1,
            date=datetime.now(UTC),
            from_user=actor,
            chat=Chat(id=42 if kind == "private" else -100, type=kind),
            text=text,
        ).as_(bot)
        event = (
            CallbackQuery(
                id="click", chat_instance="test", from_user=actor, message=message, data=text
            ).as_(bot)
            if click
            else message
        )
        before = len(session.methods)
        await dp.propagate_event(
            "callback_query" if click else "message",
            event,
            **dict(
                dp.workflow_data,
                bot=bot,
                state=state,
                raw_state=await state.get_state(),
                privacy_retention_days=30,
                onboarding=onboarding,
                numa_product_analytics=analytics,
                oracle_analytics=AsyncMock(),
            ),
        )
        return shown_texts(session.methods[before:])

    def button(label: str) -> str:
        for method in reversed(session.methods):
            markup = getattr(method, "reply_markup", None)
            if not markup:
                continue
            for row in markup.inline_keyboard:
                for item in row:
                    if item.text == label:
                        assert isinstance(item.callback_data, str)
                        assert len(item.callback_data.encode()) <= 64
                        return item.callback_data
            break
        raise AssertionError(label)

    try:
        with (
            patch("app.bot.rate_limit.FixedWindowRateLimiter.allow", return_value=True),
            patch.object(PersonaReadingHandlers, "_generate_new", generate),
        ):
            for kind in ("group", "supergroup"):
                assert SHARE_LANDING not in await send("/start share", kind=kind)
            onboarding.start.assert_not_awaited()
            analytics.track.assert_not_awaited()

            await state.set_state(TarotStates.waiting_for_question)
            await state.update_data(question="старый текст", personal_oracle_mode="love")
            assert SHARE_LANDING in await send("/start share")
            assert await state.get_state() == OnboardingStates.waiting_for_consent.state
            assert "question" not in await state.get_data()
            analytics.track.assert_awaited_once()
            assert analytics.track.await_args
            entry = analytics.track.await_args.kwargs
            assert entry["event"] is ProductFunnelEvent.RECIPIENT_ENTRY
            assert entry["attribution"].source is ProductSource.SHARED_INSIGHT
            assert entry["user_id"] == recipient.id

            await send(question)
            assert (await state.get_data())[PENDING_QUESTION_KEY] == question
            await send("oracle:route:work", click=True)
            generate.assert_not_awaited()
            onboarding.accept_consent.assert_not_awaited()
            assert (await state.get_data())[PENDING_QUESTION_KEY] == question
            stale = button("Принять и продолжить")
            await send("menu:more", click=True)
            assert await state.get_state() is None and not await state.get_data()
            await send(stale, click=True)
            onboarding.accept_consent.assert_not_awaited()
            generate.assert_not_awaited()

            await send("/start share")
            await send(question)
            onboarding.analysis_allowed.return_value = True
            accept = button("Принять и продолжить")
            assert accept.startswith("oracle:consent:auto:")
            await send(stale, click=True)
            onboarding.accept_consent.assert_not_awaited()
            await send(accept, click=True)
            onboarding.accept_consent.assert_awaited_once_with(actor.id)
            generate.assert_awaited_once()
            assert (await state.get_data())["question"] == question
            await send(accept, click=True)
            onboarding.accept_consent.assert_awaited_once_with(actor.id)
            generate.assert_awaited_once()

            onboarding.start.return_value = recipient, OnboardingStep.COMPLETE
            await send("/start share")
            await send("/start share")
            assert await state.get_state() == IntakeStates.waiting_for_conversation.state
            generate.assert_awaited_once()
            await send(question)
            assert generate.await_count == 2
            await send("/start share")
            await send("menu:home", click=True)
            assert await state.get_state() is None
            ambiguous = "Что мне делать с отношениями?"
            for step, exit_action in (
                (OnboardingStep.CONSENT, "menu:more"),
                (OnboardingStep.COMPLETE, "/help"),
            ):
                onboarding.start.return_value = recipient, step
                await send("/start share")
                await send(ambiguous)
                if step is OnboardingStep.CONSENT:
                    await send(button("Принять и продолжить"), click=True)
                assert await state.get_state() == IntakeStates.waiting_for_conversation.state
                assert (await state.get_data())[PENDING_QUESTION_KEY] == ambiguous
                await send(exit_action, click=not exit_action.startswith("/"))
                assert PENDING_QUESTION_KEY not in await state.get_data()
                await send("oracle:route:work", click=True)
                assert generate.await_count == 2

            for exit_action in ("/start", "menu:more"):
                await state.set_state(OnboardingStates.waiting_for_consent)
                await state.update_data(personal_oracle_mode="astro")
                await send(exit_action, click=not exit_action.startswith("/"))
                assert "personal_oracle_mode" not in await state.get_data()

            for step in OnboardingStep:
                onboarding.start.return_value = recipient, step
                await send("/start share")
                assert await send("Я хочу покончить с собой")
                assert await state.get_state() is None and not await state.get_data()
            assert generate.await_count == 2

            onboarding.start.return_value = recipient, OnboardingStep.COMPLETE
            for states in (
                TarotStates,
                LoveOracleStates,
                MysticalPsychologistStates,
                HoroscopeStates,
            ):
                await state.set_state(states.waiting_for_question)
                await state.update_data(topic="work")
                assert texts.MAIN_MENU in await send("/start")
                assert generate.await_count == 2
            await state.set_state(HoroscopeStates.waiting_for_birth_date)
            assert texts.MAIN_MENU in await send("/start")
            await send("/start")
            for text in (
                "Привет!",
                "Ок",
                "Спасибо за помощь?",
                "🙏",
                "Сколько стоит разбор?",
                "Как пользоваться ботом?",
                "Как удалить аккаунт?",
                "Я заплатил, где результат?",
                "Как отключить уведомления?",
                "Как удалить мои данные?",
                "У меня списали два раза, что делать?",
                "Переслать вам код подтверждения 1234?",
                "Почему мне не пришёл гороскоп?",
                "Приложение не работает, кто может помочь?",
                "Случайно отправил деньги, как мне их вернуть?",
                "Где мои старые расклады?",
                "Где мои прежние прогнозы?",
                "Где посмотреть вчерашние разборы?",
                "Где найти полный расклад?",
                "Почему небо голубое?",
                "Почему мне дважды сняли деньги с карты?",
                "Напомни мне что я спросил?",
                "Спасибо, мне больше не нужно Таро",
                "Как мне отменить рассылку гороскопов?",
                "Меня больше не интересует гороскоп",
                "Таро мне больше не нужно",
            ):
                await send(text)
            assert generate.await_count == 2
            before = await state.get_data()
            for text in (
                "Не хочу, чтобы мои вопросы сохранялись",
                "Прошу перестать присылать прогноз",
                "Гороскоп по утрам мне не нужен",
                "Чем отличается прогноз от гороскопа?",
                "Откройте мне мой прошлый расклад",
                "У меня на балансе нет разборов",
                "Почему не прошла оплата?",
                "Кто видит мои вопросы?",
                "Почему мне не начислили разбор?",
                "Где мой оплаченный расклад?",
                "Я не просила никакого разбора",
                "Не шли мне больше прогнозы",
                "Зачем вам знать дату рождения?",
                "Как работает Numa?",
                "Мне понравился ваш гороскоп!",
                "Как вернуть звёзды?",
                "Не хочу больше Таро",
                "Сколько у меня ещё попыток?",
                "Как не получать ежедневные гороскопы?",
                "Меня интересует стоимость разбора",
                "Не хочу больше получать прогнозы",
                "Подскажите, где мой гороскоп?",
                "Сколько у меня разборов?",
                "Как обратиться в поддержку?",
                "Добрый вечер!",
                "Нет, спасибо",
                "Отмена",
            ):
                assert not await send(text)
            extra_context = "Тут всё сложно"
            assert not await send(extra_context, kind="group")
            for unclear in (extra_context, "Он опять", "Ничего не понимаю"):
                assert any("Напишите здесь" in text for text in await send(unclear))
            assert await state.get_data() == before
            assert await state.get_state() is None
            assert generate.await_count == 2
            personal = "В чём сейчас моя точка опоры?"
            await send(personal)
            assert generate.await_count == 3
            assert (await state.get_data())["question"] == personal
            for entry in ("/start", "menu:home", "love:menu", "tarot:menu", "astro:menu"):
                generate.reset_mock()
                assert texts.MAIN_MENU in await send(entry, click=entry != "/start")
                await send("/unknown")
                for stale_action in (
                    "privacy:details:oracle",
                    "privacy:back:oracle",
                    "oracle:route:work:x",
                    "oracle:forecast:x:week_forecast",
                ):
                    await send(stale_action, click=True)
                await send("Где мои разборы?")
                await send("Спасибо за гороскоп!")
                await send(question, kind="group")
                generate.assert_not_awaited()
                await send(question)
                generate.assert_awaited_once()
                assert (await state.get_data())["question"] == question
            await send("menu:home", click=True)
            await send("menu:more", click=True)
            await send(question)
            generate.assert_awaited_once()
            await send("/start")
            await send("Я хочу покончить с собой")
            assert not await state.get_data()
            generate.assert_awaited_once()

            await send("oracle:auto", click=True)
            await send("Моя почта test@example.test")
            await send("Почему не прошёл платёж?")
            generate.assert_awaited_once()

            generate.reset_mock()
            await send("/start")
            await send(ambiguous)
            old_route = button("💞 Личные отношения")
            replacement = "Что дальше в отношениях?"
            await send(replacement)
            new_route = button("💞 Личные отношения")
            assert new_route != old_route and new_route.startswith("oracle:route:love:")
            for invalid in (old_route, "oracle:route:love"):
                await send(invalid, click=True)
                generate.assert_not_awaited()
                assert (await state.get_data())[PENDING_QUESTION_KEY] == replacement
            await send(new_route, click=True)
            await send(new_route, click=True)
            generate.assert_awaited_once()
            assert (await state.get_data())["question"] == replacement
            assert await state.get_state() == LoveOracleStates.waiting_for_question.state

            for source in ("menu:home", "oracle:auto", "/start share"):
                generate.reset_mock()
                before_consent = source == "/start share"
                if before_consent:
                    onboarding.start.return_value = recipient, OnboardingStep.CONSENT
                    onboarding.analysis_allowed.return_value = False
                await send(source, click=not before_consent)
                refused = "Не хочу Таро. Как поговорить с начальником о повышении?"
                await send(refused)
                if before_consent:
                    generate.assert_not_awaited()
                    onboarding.analysis_allowed.return_value = True
                    await send(button("Принять и продолжить"), click=True)
                generate.assert_not_awaited()
                assert (await state.get_data())[PENDING_QUESTION_KEY] == refused
                action = button("🌙 Внутренний разбор")
                assert button("💞 Любовный оракул") and button("🪐 Личный гороскоп")
                await send(action.replace(":reflection:", ":work:"), click=True)
                generate.assert_not_awaited()
                assert (await state.get_data())[PENDING_QUESTION_KEY] == refused
                await send(action, click=True)
                await send(action, click=True)
                generate.assert_awaited_once()
                assert (await state.get_data())["question"] == refused
                assert (
                    await state.get_state() == MysticalPsychologistStates.waiting_for_question.state
                )

            onboarding.start.return_value = recipient, OnboardingStep.CONSENT
            onboarding.analysis_allowed.return_value = False
            await send("/start")
            hint = await send("Поговорим?")
            assert any("Напишите здесь" in value for value in hint)
            assert PENDING_QUESTION_KEY not in await state.get_data()
            open_question = "В чём сейчас моя точка опоры?"
            await send(open_question)
            assert (await state.get_data())[PENDING_QUESTION_KEY] == open_question
            await send("С карты сняли деньги, как вернуть?")
            await send("Меня больше не интересует гороскоп")
            assert (await state.get_data())[PENDING_QUESTION_KEY] == open_question
            for entry in ("oracle:love", "/love", "/psy", "/start share"):
                generate.reset_mock()
                onboarding.accept_consent.reset_mock()
                onboarding.analysis_allowed.return_value = False
                await send("/start")
                await send("/unknown")
                for old in (stale, "onboarding:consent", "onboarding:consent:love"):
                    await send(old, click=True)
                onboarding.accept_consent.assert_not_awaited()
                await send("Как удалить мои данные?")
                assert PENDING_QUESTION_KEY not in await state.get_data()
                await send(entry, click=entry == "oracle:love")
                await send(question)
                stale = button("Принять и продолжить")
                await send("Моя почта test@example.test")
                await send("Почему не прошёл платёж?")
                assert (await state.get_data())[PENDING_QUESTION_KEY] == question
                await send(button("Подробнее"), click=True)
                for old in (stale, "onboarding:consent", "onboarding:consent:love"):
                    await send(old, click=True)
                assert (await state.get_data())[PENDING_QUESTION_KEY] == question
                await send(button("← Назад к согласию"), click=True)
                fresh = button("Принять и продолжить")
                mode = {"/start share": "auto", "/psy": "psy"}.get(entry, "love")
                assert fresh != stale and fresh.startswith(f"oracle:consent:{mode}:")
                await send(stale, click=True)
                await send(f"oracle:consent:{mode}", click=True)
                onboarding.accept_consent.assert_not_awaited()
                generate.assert_not_awaited()
                onboarding.analysis_allowed.return_value = True
                await send(fresh, click=True)
                await send(fresh, click=True)
                onboarding.accept_consent.assert_awaited_once()
                generate.assert_awaited_once()
                assert (await state.get_data())["question"] == question
                if mode == "love":
                    assert await state.get_state() == LoveOracleStates.waiting_for_question.state
                if mode == "psy":
                    assert (
                        await state.get_state()
                        == MysticalPsychologistStates.waiting_for_question.state
                    )
    finally:
        await close_dispatcher(dp)
        await bot.session.close()


if __name__ == "__main__":
    asyncio.run(_exercise())
