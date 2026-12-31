"""A free question can reach the real horoscope flow without another text entry."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import pytest
from aiogram.types import CallbackQuery, InlineKeyboardMarkup, MessageEntity

from app.bot import horoscope_handlers, horoscope_question
from app.bot import personal_oracle_handlers as oracle
from app.bot.followup_navigation import FollowUpNavigationMiddleware
from app.bot.horoscope_flow import HOROSCOPE_FLOW
from app.bot.horoscope_handlers import HoroscopeHandlers, HoroscopeQuestionServices
from app.bot.love_intake import PRIVACY_HINT
from app.bot.persona_flows import LOVE_ORACLE_FLOW, TAROT_FLOW
from app.bot.persona_handlers import PersonaReadingHandlers
from app.bot.reading_safety_middleware import ReadingSafetyHandoffMiddleware
from app.bot.reading_story_context import STORY_CONTINUATION_ID_KEY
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
        ("Что меня ждёт в ближайший месяц по натальной карте?", "ask_scope"),
        ("Прогноз на осень по моей карте рождения", "ask_scope"),
        ("Что будет осенью по натальной карте?", "ask_scope"),
        ("Что меня ждёт в октябре по карте рождения?", "ask_scope"),
        ("Подскажи по натальной карте, что меня ждёт зимой?", "ask_scope"),
        ("Что мне сегодня подсказывают звёзды по моей дате рождения?", "day_forecast"),
        ("Личный гороскоп не на сегодня, а на эту неделю", "week_forecast"),
        ("Гороскоп не на неделю, а на месяц", "month_forecast"),
        ("Вчера была встреча. Дай гороскоп на месяц", "month_forecast"),
        ("Хочу прогноз на октябрь по натальной карте", "ask_scope"),
        ("Гороскоп на 30 дней", "ask_scope"),
        ("Что меня ждёт в течение двух недель по карте рождения?", "ask_scope"),
        ("Что меня ждёт в ближайшие две недели по натальной карте?", "ask_scope"),
        ("Хочу гороскоп на эту неделю", "week_forecast"),
        ("Я родилась в октябре. Что в моей натальной карте про работу?", "natal_profile"),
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


@pytest.mark.parametrize(
    "question",
    ["Что меня ждёт на осень?", "Хочу прогноз на неделю", "Что будет на этой неделе?"],
)
async def test_direct_astrology_scope_conflict_preserves_question_and_practice(
    monkeypatch: pytest.MonkeyPatch, question: str
) -> None:
    chat, services = _chat(monkeypatch)
    handler = HoroscopeHandlers()
    await handler.select_topic(
        _click("astro:topic:month_forecast"), chat.state, chat.onboarding, 30
    )
    with patch.object(HoroscopeHandlers, "_deliver", new_callable=AsyncMock):
        await handler.receive_question(
            _message().model_copy(update={"text": question}),
            chat.state,
            chat.onboarding,
            services.use_case,
            services.renderer,
            "test",
            30,
        )
        services.use_case.create_preview.assert_not_called()
        screen = chat.screen.await_args_list[-1]
        assert "календарн" in screen.args[2]
        rows = screen.kwargs["reply_markup"].inline_keyboard
        assert [row[0].text for row in rows[1:4]] == ["Сегодня", "Эта неделя", "Этот месяц"]
        action = rows[2][0].callback_data
        assert len(rows) == 5 and question not in action
        for _ in range(2):
            await oracle.choose_forecast_scope(
                _click(action), chat.state, chat.onboarding, services, {}
            )
    services.use_case.create_preview.assert_awaited_once()
    _, request = services.use_case.create_preview.await_args.args
    assert request.question == question and request.topic is HoroscopeScope.WEEK_FORECAST


@pytest.mark.parametrize(
    ("question", "continuation"),
    [
        ("Вчера была встреча. Чего ждать?", None),
        ("Вчера была встреча. Дай гороскоп на месяц", None),
        ("Как пройдёт этот месяц?", None),
        ("Молчит два дня. Дайте прогноз на месяц", None),
        ("Встречу перенесли на осень", "story"),
        ("Мы запланировали поездку на осень", "update"),
    ],
)
async def test_direct_astrology_uses_selected_period_without_reconfirmation(
    monkeypatch: pytest.MonkeyPatch, question: str, continuation: str | None
) -> None:
    chat, services = _chat(monkeypatch)
    handler = HoroscopeHandlers()
    await handler.select_topic(
        _click("astro:topic:month_forecast"), chat.state, chat.onboarding, 30
    )
    anchor = uuid4()
    if continuation == "story":
        await chat.state.update_data({STORY_CONTINUATION_ID_KEY: str(anchor)})
    parent = anchor if continuation == "update" else None
    with patch.object(HoroscopeHandlers, "_deliver", new_callable=AsyncMock):
        await handler.receive_question(
            _message().model_copy(update={"text": question}),
            chat.state,
            chat.onboarding,
            services.use_case,
            services.renderer,
            "test",
            30,
            continuation_reading_id=parent,
        )
    services.use_case.create_preview.assert_awaited_once()
    _, request = services.use_case.create_preview.await_args.args
    assert request.question == question and request.topic is HoroscopeScope.MONTH_FORECAST
    assert request.continuation_reading_id == parent
    if continuation == "story":
        assert (await chat.state.get_data())[STORY_CONTINUATION_ID_KEY] == str(anchor)


@pytest.mark.parametrize("method", ["link", "entity"])
async def test_direct_astro_filters_contacts_before_consent(
    monkeypatch: pytest.MonkeyPatch, method: str
) -> None:
    chat, services = _chat(monkeypatch)
    await chat.state.set_state(OnboardingStates.waiting_for_consent)
    await chat.state.update_data(personal_oracle_mode="astro")
    before = await chat.state.get_data()
    text = "Хочу прогноз на осень для " + ("example.org" if method == "link" else "Имя")
    entities = (
        [MessageEntity(type="text_mention", offset=len(text) - 3, length=3)]
        if method == "entity"
        else []
    )
    await oracle.capture_question_before_consent(
        _message().model_copy(update={"text": text, "entities": entities}), chat.state, 30
    )
    assert chat.text.await_args_list[-1].args[0] == PRIVACY_HINT
    assert await chat.state.get_data() == before
    services.profiles.load.assert_not_called()


@pytest.mark.parametrize("method", ["phone", "mention", "entity"])
async def test_direct_period_correction_does_not_save_contact_details(
    monkeypatch: pytest.MonkeyPatch, method: str
) -> None:
    chat, services = _chat(monkeypatch)
    handler = HoroscopeHandlers()
    await handler.select_topic(
        _click("astro:topic:month_forecast"), chat.state, chat.onboarding, 30
    )
    before = await chat.state.get_data()
    text = (
        "Хочу прогноз на осень. "
        + {"phone": "+7 000 000 00 00", "mention": "@example", "entity": "Имя"}[method]
    )
    entities = (
        [MessageEntity(type="text_mention", offset=len(text) - 3, length=3)]
        if method == "entity"
        else []
    )
    await handler.receive_question(
        _message().model_copy(update={"text": text, "entities": entities}),
        chat.state,
        chat.onboarding,
        services.use_case,
        services.renderer,
        "test",
        30,
    )
    assert await chat.state.get_data() == before
    assert chat.text.await_args_list[-1].args[0] == PRIVACY_HINT
    services.use_case.create_preview.assert_not_called()


async def test_old_scope_draft_with_contact_is_discarded(monkeypatch: pytest.MonkeyPatch) -> None:
    chat, services = _chat(monkeypatch)
    await chat.state.update_data(
        {
            horoscope_question.SCOPE_CHOICE_KEY: "old",
            oracle.PENDING_QUESTION_KEY: "Дай гороскоп @someone",
        }
    )
    await _submit(chat, services, "На месяц")
    assert oracle.PENDING_QUESTION_KEY not in await chat.state.get_data()
    services.profiles.load.assert_not_called()
    services.use_case.create_preview.assert_not_called()


async def test_legacy_question_is_checked_again_after_profile_setup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    chat, services = _chat(monkeypatch)
    await chat.state.update_data(
        {horoscope_question.ROUTED_QUESTION: "Дай гороскоп @someone", "topic": "day_forecast"}
    )
    await HoroscopeHandlers()._resume_question(
        _message(), _USER.id, chat.state, chat.onboarding, services, _OWNER
    )
    assert horoscope_question.ROUTED_QUESTION not in await chat.state.get_data()
    services.use_case.create_preview.assert_not_called()
    services.analytics.track.assert_not_called()


@pytest.mark.parametrize(
    ("reply", "scope"),
    [
        ("Тогда на месяц", HoroscopeScope.MONTH_FORECAST),
        ("Тогда на месяц?", HoroscopeScope.MONTH_FORECAST),
        ("Эта неделя", HoroscopeScope.WEEK_FORECAST),
        ("На сегодня, пожалуйста", HoroscopeScope.DAY_FORECAST),
    ],
)
async def test_short_scope_reply_uses_existing_question_once(
    monkeypatch: pytest.MonkeyPatch, reply: str, scope: HoroscopeScope
) -> None:
    chat, services = _chat(monkeypatch)
    question = "Что меня ждёт осенью по натальной карте?"
    await _submit(chat, services, question)
    keyboard = chat.screen.await_args_list[-1].kwargs["reply_markup"]
    action = keyboard.inline_keyboard[1][0].callback_data
    with patch.object(HoroscopeHandlers, "_deliver", new_callable=AsyncMock):
        await _submit(chat, services, reply)
        await oracle.choose_forecast_scope(
            _click(action), chat.state, chat.onboarding, services, {}
        )
    services.use_case.create_preview.assert_awaited_once()
    _, request = services.use_case.create_preview.await_args.args
    assert request.topic is scope and request.question == question


async def test_short_scope_reply_rechecks_consent_and_safety(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    chat, services = _chat(monkeypatch)
    await _submit(chat, services, "Хочу личный гороскоп на осень")
    chat.onboarding.analysis_allowed.return_value = False
    await _submit(chat, services, "На месяц")
    services.profiles.load.assert_not_called()
    services.use_case.create_preview.assert_not_called()
    assert not await chat.state.get_data()

    await chat.state.set_state(IntakeStates.waiting_for_conversation)
    await chat.state.update_data(
        {oracle.PENDING_QUESTION_KEY: "Я не хочу жить", horoscope_question.SCOPE_CHOICE_KEY: "old"}
    )
    handler = AsyncMock()
    await ReadingSafetyHandoffMiddleware()(
        handler, _message().model_copy(update={"text": "На месяц"}), {"state": chat.state}
    )
    handler.assert_not_called()
    assert not await chat.state.get_data()


@pytest.mark.parametrize(
    "refusal",
    ["Таро я не хочу", "Таро мне не нужно", "Только без Таро", "Не хочу расклад на картах"],
)
async def test_refusal_keeps_the_requested_week_and_stays_off_the_picker(
    monkeypatch: pytest.MonkeyPatch, refusal: str
) -> None:
    chat, services = _chat(monkeypatch)
    question = f"{refusal}, составь мне личный гороскоп"
    await _submit(chat, services, question)
    keyboard = chat.screen.await_args_list[-1].kwargs["reply_markup"]
    assert all(row[0].text != "Таро" for row in keyboard.inline_keyboard)
    services.use_case.create_preview.assert_not_called()
    with patch.object(HoroscopeHandlers, "_deliver", new_callable=AsyncMock):
        await _submit(chat, services, question + " на эту неделю")
    services.use_case.create_preview.assert_awaited_once()
    _, request = services.use_case.create_preview.await_args.args
    assert request.topic is HoroscopeScope.WEEK_FORECAST
    assert request.question == question + " на эту неделю"


@pytest.mark.parametrize("declined", [True, False])
async def test_old_forecast_options_cannot_restore_a_declined_practice(
    monkeypatch: pytest.MonkeyPatch, declined: bool
) -> None:
    chat, services = _chat(monkeypatch)
    question = "Таро или гороскоп на неделю?"
    await _submit(chat, services, question)
    keyboard = chat.screen.await_args_list[-1].kwargs["reply_markup"]
    action = next(row[0].callback_data for row in keyboard.inline_keyboard if row[0].text == "Таро")
    if declined:
        # The old release offered Tarot even though the saved question excluded it.
        question = "Таро я не хочу, составь мне личный гороскоп на эту неделю"
        await chat.state.update_data({oracle.PENDING_QUESTION_KEY: question})
    with patch.object(PersonaReadingHandlers, "_generate_new", new_callable=AsyncMock) as gen:
        for _ in range(2):
            await oracle.choose_forecast_scope(
                _click(action), chat.state, chat.onboarding, services, {}
            )
    data = await chat.state.get_data()
    if declined:
        gen.assert_not_awaited()
        assert data[oracle.PENDING_QUESTION_KEY] == question
    else:
        gen.assert_awaited_once()
        assert data["question"] == question
        assert await chat.state.get_state() == TAROT_FLOW.states.waiting_for_question.state
    services.profiles.load.assert_not_called()


async def test_user_can_choose_astrology_after_declining_tarot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    chat, services = _chat(monkeypatch)
    question = "Как поговорить с начальником о повышении? Только без Таро."
    await _submit(chat, services, question)
    keyboard = chat.screen.await_args_list[-1].kwargs["reply_markup"]
    actions = [row[0].callback_data for row in keyboard.inline_keyboard]
    assert not any(":work:" in action or ":tarot" in action for action in actions)
    astro = next(action for action in actions if ":astro:" in action)
    await oracle.choose_personal_route(_click(astro), chat.state, chat.onboarding, {})
    services.profiles.load.assert_not_called()
    keyboard = chat.screen.await_args_list[-1].kwargs["reply_markup"]
    assert all(row[0].text != "Таро" for row in keyboard.inline_keyboard)
    with patch.object(HoroscopeHandlers, "_deliver", new_callable=AsyncMock):
        await _submit(chat, services, "Тогда на месяц")
    services.use_case.create_preview.assert_awaited_once()
    _, request = services.use_case.create_preview.await_args.args
    assert request.topic is HoroscopeScope.MONTH_FORECAST
    assert request.question == question
