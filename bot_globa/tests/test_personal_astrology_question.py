"""A free question can reach the real horoscope flow without another text entry."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from aiogram.types import CallbackQuery, InlineKeyboardMarkup

from app.bot import horoscope_handlers, horoscope_question
from app.bot import personal_oracle_handlers as oracle
from app.bot.followup_navigation import FollowUpNavigationMiddleware
from app.bot.horoscope_flow import HOROSCOPE_FLOW
from app.bot.horoscope_handlers import HoroscopeHandlers, HoroscopeQuestionServices
from app.bot.persona_flows import LOVE_ORACLE_FLOW, TAROT_FLOW
from app.bot.reading_safety_middleware import ReadingSafetyHandoffMiddleware
from app.bot.states import HoroscopeStates, IntakeStates, OnboardingStates
from app.domain.birth_profile import BirthProfileConsentStatus
from app.domain.horoscope import HoroscopeScope
from tests.test_birth_place_lookup import MOSCOW, _service
from tests.test_reading_followup_delivery import _OWNER, _USER, ChatSession, _message

_WEEK = "Хочу астрологический прогноз на неделю по работе"


@pytest.mark.parametrize(
    ("question", "topic"),
    [
        (_WEEK, "week_forecast"),
        ("Что в моей натальной карте про отношения?", "natal_profile"),
        ("Сделай ПЕРСОНАЛЬНЫЙ гороскоп на месяц", "month_forecast"),
        ("Какие у меня сегодня транзиты по натальной карте?", "day_forecast"),
        ("Нужен гороскоп на сегодня про любовь и работу", "day_forecast"),
        ("Личный гороскоп на сегодня", "day_forecast"),
        ("Астропрогноз на эту неделю", "week_forecast"),
        ("Что говорит астрология про мою карьеру?", "ask_scope"),
        ("Что скажет астролог про мою неделю?", "week_forecast"),
        ("Сделаем прогноз на сегодня или натальную карту?", "ask_scope"),
        ("Хочу мой гороскоп на завтра", "ask_scope"),
        ("Гороскоп на следующую неделю", "ask_scope"),
        ("Нужен гороскоп на неделю и месяц", "ask_scope"),
        ("Выбрать Таро или гороскоп на сегодня?", "ask_scope"),
        ("Сделай расклад по картам или гороскоп на неделю", "ask_scope"),
        ("Сегодня по картам или гороскоп?", "ask_scope"),
    ],
)
def test_explicit_astrology_overrides_subject_but_never_guesses_period(
    question: str, topic: str
) -> None:
    choice = oracle.choose_route(question)
    assert choice.flow is HOROSCOPE_FLOW
    assert choice.topic == topic
    assert oracle.needs_route_clarification(question) == (topic == "ask_scope")


@pytest.mark.parametrize(
    "question",
    [
        "Стоит ли менять работу на этой неделе?",
        "Я работаю астрологом, стоит ли сменить работу?",
        "Мой муж астролог, почему мы всё время спорим?",
        "Хочу Таро, без гороскопа",
        "Не хочу астрологию, расклад на работу",
        "Астролог сказал, что я встречу любовь. Стоит ли написать ему?",
        "Я Овен. Как поговорить с начальником?",
        "Я по гороскопу Овен, сегодня мне предложили работу",
        "Гороскоп мне не нужен, посмотри расклад на картах сегодня",
        "Я читаю гороскопы. Почему я всё время тревожусь?",
    ],
)
def test_time_or_incidental_mentions_do_not_trigger_birth_intake(question: str) -> None:
    assert oracle.choose_route(question).flow is not HOROSCOPE_FLOW
    for mode, expected in (("love", LOVE_ORACLE_FLOW), ("tarot", TAROT_FLOW)):
        explicit = oracle.route_within_practice(_WEEK, mode)
        assert explicit is not None and explicit.flow is expected


def _click(data: str) -> CallbackQuery:
    return CallbackQuery(
        id="sample",
        chat_instance="chat",
        from_user=_USER.model_copy(update={"language_code": "ru"}),
        message=_message(),
        data=data,
    )


def _chat(monkeypatch: pytest.MonkeyPatch) -> tuple[ChatSession, AsyncMock]:
    chat = ChatSession(monkeypatch)
    chat.onboarding.analysis_allowed.return_value = True
    for module in (oracle, horoscope_question, horoscope_handlers):
        monkeypatch.setattr(module, "show_screen", chat.screen)
    services = AsyncMock(spec=HoroscopeQuestionServices)
    services.profiles = AsyncMock()
    services.analytics = AsyncMock()
    services.use_case = AsyncMock()
    services.profiles.consent_state.return_value = SimpleNamespace(
        status=BirthProfileConsentStatus.GRANTED
    )
    services.profiles.load.return_value = object()
    return chat, services


async def _submit(chat: ChatSession, services: AsyncMock, question: str) -> None:
    await chat.state.set_state(IntakeStates.waiting_for_conversation)
    await oracle.receive_personal_question(
        _message().model_copy(update={"text": question}),
        chat.state,
        chat.onboarding,
        {},
        30,
        services,
    )


@pytest.mark.parametrize("mode", ["auto", "astro"])
@pytest.mark.parametrize("profile", ["ready", "unknown", "known", "decline"])
async def test_consent_then_profile_resumes_one_original_question(
    monkeypatch: pytest.MonkeyPatch, mode: str, profile: str
) -> None:
    chat, services = _chat(monkeypatch)
    chat.onboarding.analysis_allowed.return_value = False
    if profile != "ready":
        services.profiles.consent_state.return_value = None
    await chat.state.update_data(personal_oracle_mode=mode)
    await oracle.capture_question_before_consent(
        _message().model_copy(update={"text": _WEEK}), chat.state, 30
    )
    assert await chat.state.get_state() == OnboardingStates.waiting_for_consent.state
    await oracle.choose_personal_route(_click("oracle:route:work"), chat.state, chat.onboarding, {})
    services.profiles.consent_state.assert_not_called()
    services.use_case.create_preview.assert_not_called()
    chat.onboarding.analysis_allowed.return_value = True
    action = (
        chat.screen.await_args_list[-1].kwargs["reply_markup"].inline_keyboard[0][0].callback_data
    )
    assert action and action.startswith(f"oracle:consent:{mode}:")
    consent = _click(action)
    with patch.object(HoroscopeHandlers, "_deliver", new_callable=AsyncMock):
        await oracle.accept_personal_oracle_consent(
            consent, chat.state, chat.onboarding, services, 30, {}
        )
        if profile != "ready":
            assert await chat.state.get_state() == HoroscopeStates.waiting_for_consent.state
            services.use_case.create_preview.assert_not_called()
            handler = HoroscopeHandlers()
            if profile == "decline":
                await handler.decline_consent(_click("astro:consent:decline"), chat.state)
                assert not await chat.state.get_data()
                services.use_case.create_preview.assert_not_called()
                return
            await handler.grant_consent(
                _click("astro:consent:grant"), chat.state, chat.onboarding, services.profiles, 30
            )
            await chat.state.update_data(
                birth_date="2000-01-01", place=horoscope_handlers._place_payload(MOSCOW)
            )
            await chat.state.set_state(HoroscopeStates.waiting_for_birth_time)
            if profile == "known":
                await handler.receive_birth_time(
                    _message().model_copy(update={"text": "12:30"}),
                    chat.state,
                    chat.onboarding,
                    services.profiles,
                    _service(),
                    30,
                    services,
                )
            else:
                await handler.skip_birth_time(
                    _click("astro:time:unknown"),
                    chat.state,
                    chat.onboarding,
                    services.profiles,
                    _service(),
                    30,
                    services,
                )
            services.profiles.save.assert_awaited_once()
        await oracle.accept_personal_oracle_consent(
            consent, chat.state, chat.onboarding, services, 30, {}
        )
    chat.onboarding.accept_consent.assert_awaited_once()
    services.use_case.create_preview.assert_awaited_once()
    owner, request = services.use_case.create_preview.await_args.args
    assert owner == _OWNER and request.topic is HoroscopeScope.WEEK_FORECAST
    assert request.question == _WEEK and request.context is None
    assert await chat.state.get_data() == {"topic": "week_forecast", "question": _WEEK}
    assert _WEEK not in str(services.analytics.track.await_args)


async def test_two_scope_pickers_cannot_reuse_or_exchange_questions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    chat, services = _chat(monkeypatch)
    buttons = []
    for question in ("Гороскоп на месяц или на неделю?", "Какой гороскоп подойдёт для работы?"):
        await _submit(chat, services, question)
        keyboard: InlineKeyboardMarkup = chat.screen.await_args_list[-1].kwargs["reply_markup"]
        action = keyboard.inline_keyboard[1][0].callback_data
        assert action and len(action.encode()) <= 64 and question not in action
        buttons.append(action)
    services.profiles.load.assert_not_called()
    with patch.object(HoroscopeHandlers, "_deliver", new_callable=AsyncMock):
        for action in (
            buttons[0],
            buttons[1].replace("day_forecast", "tarot"),
            buttons[1],
            buttons[1],
        ):
            await oracle.choose_forecast_scope(
                _click(action), chat.state, chat.onboarding, services, {}
            )
    services.use_case.create_preview.assert_awaited_once()
    _, request = services.use_case.create_preview.await_args.args
    assert request.question == question and request.topic is HoroscopeScope.DAY_FORECAST


@pytest.mark.parametrize(
    "question",
    [
        "Покажи общий гороскоп на сегодня",
        "Гороскоп для всех знаков на сегодня",
        "Гороскоп на сегодня для Овна",
        "Гороскоп на сегодня",
        "☀️ Гороскоп на сегодня",
        "Какой гороскоп на сегодня?",
        "Где мой ежедневный гороскоп?",
        "Общий прогноз по гороскопу на сегодня",
    ],
)
async def test_public_horoscope_offers_daily_without_looking_up_birth_details(
    monkeypatch: pytest.MonkeyPatch, question: str
) -> None:
    chat, services = _chat(monkeypatch)
    await _submit(chat, services, question)
    keyboard: InlineKeyboardMarkup = chat.screen.await_args_list[-1].kwargs["reply_markup"]
    assert keyboard.inline_keyboard[0][0].callback_data == "daily:all"
    services.profiles.consent_state.assert_not_called()
    services.profiles.load.assert_not_called()
    services.use_case.create_preview.assert_not_called()
    data = {"state": chat.state, "raw_state": await chat.state.get_state()}
    await FollowUpNavigationMiddleware()(AsyncMock(), _click("daily:all"), data)
    assert not await chat.state.get_data()


async def test_repeated_scope_click_cannot_discard_a_profile_in_progress(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    chat, services = _chat(monkeypatch)
    services.profiles.consent_state.return_value = None
    question = "Сделай персональный гороскоп"
    await _submit(chat, services, question)
    keyboard: InlineKeyboardMarkup = chat.screen.await_args_list[-1].kwargs["reply_markup"]
    action = keyboard.inline_keyboard[2][0].callback_data
    assert action
    for _ in range(2):
        event = _click(action)
        data = {"state": chat.state, "raw_state": await chat.state.get_state()}
        await FollowUpNavigationMiddleware()(AsyncMock(), event, data)
        await oracle.choose_forecast_scope(event, chat.state, chat.onboarding, services, {})
        assert await chat.state.get_state() == HoroscopeStates.waiting_for_consent.state
        assert (await chat.state.get_data())[horoscope_question.ROUTED_QUESTION] == question
    services.profiles.consent_state.assert_awaited_once()
    services.use_case.create_preview.assert_not_called()


@pytest.mark.parametrize("stage", ["picker", "profile"])
async def test_leaving_the_flow_drops_the_sensitive_draft(
    monkeypatch: pytest.MonkeyPatch, stage: str
) -> None:
    chat, services = _chat(monkeypatch)
    services.profiles.consent_state.return_value = None
    await _submit(chat, services, "Дай гороскоп" if stage == "picker" else _WEEK)
    assert await chat.state.get_data()
    data = {"state": chat.state, "raw_state": await chat.state.get_state()}
    await FollowUpNavigationMiddleware()(AsyncMock(), _click("daily:settings"), data)
    assert data["raw_state"] is None
    assert not await chat.state.get_data()
    services.use_case.create_preview.assert_not_called()


async def test_an_unsafe_saved_scope_question_is_not_resumed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    chat, _ = _chat(monkeypatch)
    await chat.state.set_state(IntakeStates.waiting_for_conversation)
    await chat.state.update_data(
        {oracle.PENDING_QUESTION_KEY: "Я не хочу жить. Что скажет гороскоп?"}
    )
    handler = AsyncMock()
    await ReadingSafetyHandoffMiddleware()(
        handler, _click("oracle:forecast:token:day_forecast"), {"state": chat.state}
    )
    handler.assert_not_called()
    assert not await chat.state.get_data()
    assert "Сейчас важнее ваша безопасность" in chat.text.await_args_list[-1].args[0]
