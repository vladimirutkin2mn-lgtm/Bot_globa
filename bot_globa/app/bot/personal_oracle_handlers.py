"""One personal-oracle entry point over the existing reading mechanics."""

from __future__ import annotations

from aiogram import F, Router
from aiogram.filters import BaseFilter, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from app.bot import consent, keyboards, texts, work_phrase
from app.bot.game_entry_events import WORK_ASK, track_game_entry
from app.bot.home_question import (
    HOME_QUESTION,
    HomeQuestionFilter,
    accepts_question,
    can_answer_boundary_request,
)
from app.bot.horoscope_flow import HOROSCOPE_FLOW
from app.bot.horoscope_handlers import HoroscopeHandlers, HoroscopeQuestionServices
from app.bot.horoscope_question import (
    ASK_SCOPE,
    DRAFT_QUESTION_KEY,
    SCOPE_CHOICE_KEY,
    SCOPE_PREFIX,
    SCOPES,
    ask_scope,
    declined_practices,
    period_reply,
)
from app.bot.love_intake import (
    BOUNDARY_HINT,
    CANCEL_HINT,
    PRIVACY_HINT,
    answer_love_hint,
    love_input_hint,
)
from app.bot.numa_runtime_analytics import typed_question
from app.bot.persona_flow import QUESTION_LIMIT, PersonaFlow
from app.bot.persona_flows import LOVE_ORACLE_FLOW, MYSTICAL_PSYCHOLOGIST_FLOW, REFLECTION_HINT
from app.bot.persona_handlers import PersonaReadingHandlers, PersonaReadings
from app.bot.personal_routing import (
    RouteChoice,
    choose_route,
    needs_route_clarification,
    route_from_clarification,
    route_within_practice,
)
from app.bot.reading_continuation_input import (
    SMALL_TALK,
    WITHOUT_CONTEXT,
    answer_continuation_hint,
    asks_remaining,
    continuation_hint,
)
from app.bot.reading_return import (
    RESTORED_PREVIEW,
    ReadingReturnFilter,
    offer_reading_return,
)
from app.bot.reading_share_handlers import SHARE_INTAKE_KEY
from app.bot.safety_intake import SafetyIntake, state_name
from app.bot.scene_media import Scene
from app.bot.screen import show_screen
from app.bot.states import DIRECT_MODE_KEY, IntakeStates, OnboardingStates
from app.providers.analytics import OracleProductEvent
from app.providers.numa_product_analytics import QuestionOrigin
from app.services.birth_profile import BirthProfileService
from app.services.numa_product_analytics import NumaProductAnalytics
from app.services.onboarding import OnboardingService, TelegramIdentity
from app.services.oracle_product_analytics import OracleProductAnalytics

__all__ = [
    "RouteChoice",
    "choose_route",
    "needs_route_clarification",
    "route_from_clarification",
    "route_within_practice",
    "router",
]

router = Router(name="personal_oracle")

AUTO_CALLBACK = "oracle:auto"
TAROT_CALLBACK = "oracle:tarot"
LOVE_CALLBACK = "oracle:love"
ASTRO_CALLBACK = "oracle:astro"
_CONSENT_PREFIX = "oracle:consent:"
CONSENT_DETAILS = "privacy:details:oracle"
CONSENT_BACK = "privacy:back:oracle"
_DETAILS_OPEN = "oracle_consent_details"
_ROUTE_PREFIX = "oracle:route:"
_ROUTE_KEY = "personal_oracle_route_token"
# The safety middleware rechecks drafts saved by earlier releases on either resume action.
PERSONAL_QUESTION_RESUME_PREFIXES = (_CONSENT_PREFIX, _ROUTE_PREFIX, SCOPE_PREFIX)
PENDING_QUESTION_KEY = DRAFT_QUESTION_KEY
_DIRECT_PRACTICES = frozenset({"tarot", "love", "psy"})

AUTO_PROMPT = (
    "✨ <b>Расскажите Numa</b>\n\n"
    "Опишите одним сообщением, что происходит и что больше всего не даёт покоя. "
    "Не нужно выбирать практику или формулировать вопрос особым образом — Numa сама поймёт, "
    "какой способ разбора здесь уместнее."
)
ROUTE_CLARIFICATION = "Здесь можно посмотреть на ситуацию по-разному. Что для вас сейчас главное?"
HOME_HINT = "Напишите здесь, что хотите понять. Например, «Стоит ли мне менять работу?»"
INVALID_QUESTION = "Расскажите ситуацию обычным текстовым сообщением до 8000 символов."


class PlainTextBeforeConsentFilter(BaseFilter):
    """Match a real question before consent without swallowing slash commands."""

    async def __call__(self, message: Message) -> bool:
        return bool(message.text and not message.text.lstrip().startswith("/"))


def route_feedback(choice: RouteChoice) -> str:
    """Tell an auto-routed user what Numa understood without adding another decision."""

    if choice.flow is HOROSCOPE_FLOW:
        return "🪐 Посмотрю на ваш вопрос по личной карте."
    if choice.flow is LOVE_ORACLE_FLOW:
        return "💞 Любовный оракул · посмотрим, что видно по поступкам и о чём пока рано судить."
    if choice.flow is MYSTICAL_PSYCHOLOGIST_FLOW:
        if choice.topic == "repeating_pattern":
            return "🌙 Внутренний разбор · посмотрим, с чего начинается эта реакция."
        if choice.topic == "decision":
            return "🌙 Внутренний разбор · посмотрим, что тянет вас в разные стороны."
        return "🌙 Внутренний разбор · посмотрим, что могло вызвать вашу реакцию."
    if choice.topic == "work":
        return "🔮 Здесь вопрос про работу и решения. Посмотрю через Таро…"
    if choice.topic == "decision":
        return "🔮 Здесь вопрос про выбор и последствия. Собираю расклад…"
    return "🔮 Здесь лучше посмотреть на ситуацию через Таро. Собираю расклад…"


def should_announce_route(mode: str) -> bool:
    """Only Numa's automatic choice needs explanation; explicit practices already are clear."""

    return mode == "auto"


def personal_oracle_safety_intake() -> SafetyIntake:
    """Protect the free-form Numa entry before its question is routed to a persona."""

    return SafetyIntake(
        persona_code="personal_oracle",
        question_state=state_name(IntakeStates.waiting_for_conversation),
        handoff_keyboard=_question_keyboard,
    )


@router.callback_query(F.data.in_({AUTO_CALLBACK, TAROT_CALLBACK, LOVE_CALLBACK, work_phrase.ASK}))
async def start_personal_oracle(
    callback: CallbackQuery,
    state: FSMContext,
    onboarding: OnboardingService,
    privacy_retention_days: int,
    oracle_analytics: OracleProductAnalytics | None = None,
    numa_product_analytics: NumaProductAnalytics | None = None,
) -> None:
    await callback.answer()
    if not isinstance(callback.message, Message):
        return
    mode = (
        "auto"
        if callback.data == work_phrase.ASK
        else (callback.data or "").removeprefix("oracle:")
    )
    await _ensure_user(callback, onboarding)
    if not await onboarding.analysis_allowed(callback.from_user.id):
        await _ask_consent(callback.message, state, privacy_retention_days, mode)
    else:
        await _open_mode(
            callback.message, callback.from_user.id, state, mode, onboarding, oracle_analytics
        )
    if callback.data == work_phrase.ASK and numa_product_analytics is not None:
        await track_game_entry(onboarding, callback.from_user.id, numa_product_analytics, WORK_ASK)


@router.callback_query(F.data == ASTRO_CALLBACK)
async def start_astrology(
    callback: CallbackQuery,
    state: FSMContext,
    onboarding: OnboardingService,
    birth_profile_service: BirthProfileService,
    privacy_retention_days: int,
) -> None:
    await _ensure_user(callback, onboarding)
    if not await onboarding.analysis_allowed(callback.from_user.id):
        await callback.answer()
        if isinstance(callback.message, Message):
            await _ask_consent(callback.message, state, privacy_retention_days, "astro")
        return
    await HoroscopeHandlers().start_from_menu(
        callback,
        state,
        onboarding,
        birth_profile_service,
        privacy_retention_days,
    )


@router.message(OnboardingStates.waiting_for_consent, PlainTextBeforeConsentFilter())
async def capture_question_before_consent(
    message: Message,
    state: FSMContext,
    privacy_retention_days: int,
) -> None:
    """Preserve first-screen text and ask consent before any routing or generation."""

    question = _bounded_text(message)
    if question is None:
        await message.answer(INVALID_QUESTION)
        return
    data = await state.get_data()
    raw_mode = data.get(DIRECT_MODE_KEY) or data.get(consent.DESTINATION)
    if raw_mode == "astro" and love_input_hint(question, message) == PRIVACY_HINT:
        await message.answer(PRIVACY_HINT)
        return
    if raw_mode == "psy" and question.casefold().rstrip(".!? ") == "нет":
        await answer_love_hint(message, state, CANCEL_HINT)
        return
    if raw_mode in ("love", "psy", "auto", None):
        hint = love_input_hint(question, message)
        if (
            hint == BOUNDARY_HINT
            and data.get(HOME_QUESTION)
            and not can_answer_boundary_request(message)
        ):
            return
        if hint and (
            raw_mode in ("love", "psy")
            or hint == BOUNDARY_HINT
            or (hint == CANCEL_HINT and PENDING_QUESTION_KEY in data)
        ):
            await answer_love_hint(message, state, hint)
            return
        if hint == PRIVACY_HINT:
            return
    if not accepts_question(message, home=False):
        if raw_mode == "psy":
            await message.answer(REFLECTION_HINT)
        return
    if data.get(HOME_QUESTION) and not accepts_question(message, home=True):
        await show_screen(
            message,
            Scene.ONBOARDING_START,
            HOME_HINT,
            reply_markup=keyboards.onboarding_intro_keyboard(),
            state=state,
        )
        return
    mode = (
        raw_mode
        if isinstance(raw_mode, str) and raw_mode in {*_DIRECT_PRACTICES, "astro"}
        else "auto"
    )
    if data.get(_DETAILS_OPEN):
        await message.answer("Вернитесь к условиям, чтобы продолжить.")
        return
    await state.update_data(
        {DIRECT_MODE_KEY: mode, PENDING_QUESTION_KEY: question, HOME_QUESTION: False}
    )
    await state.set_state(OnboardingStates.waiting_for_consent)
    await show_screen(
        message,
        Scene.ONBOARDING_CONSENT,
        texts.CONSENT.format(days=privacy_retention_days),
        reply_markup=_consent_keyboard(await consent.issue_personal_accept(state, mode)),
        state=state,
    )


@router.callback_query(F.data.in_({CONSENT_DETAILS, CONSENT_BACK}))
async def personal_consent_details(
    callback: CallbackQuery, state: FSMContext, privacy_retention_days: int
) -> None:
    """Showing or dismissing the privacy policy never grants consent."""

    data = await state.get_data()
    mode = data.get(DIRECT_MODE_KEY)
    opening = callback.data == CONSENT_DETAILS
    if (
        not isinstance(callback.message, Message)
        or await state.get_state() != OnboardingStates.waiting_for_consent.state
        or mode not in {"auto", "tarot", "love", "astro", "psy"}
        or opening == bool(data.get(_DETAILS_OPEN))
    ):
        await callback.answer("Эта кнопка уже неактуальна.")
        return
    await callback.answer()
    await state.update_data({_DETAILS_OPEN: opening})
    await show_screen(
        callback.message,
        Scene.PRIVACY if opening else Scene.ONBOARDING_CONSENT,
        (texts.PRIVACY_INFO if opening else texts.CONSENT).format(days=privacy_retention_days),
        reply_markup=keyboards.privacy_keyboard("oracle")
        if opening
        else _consent_keyboard(await consent.issue_personal_accept(state, mode)),
        state=state,
    )


@router.callback_query(F.data.startswith(_CONSENT_PREFIX))
async def accept_personal_oracle_consent(
    callback: CallbackQuery,
    state: FSMContext,
    onboarding: OnboardingService,
    horoscope_questions: HoroscopeQuestionServices,
    privacy_retention_days: int,
    persona_readings: PersonaReadings,
    oracle_analytics: OracleProductAnalytics | None = None,
) -> None:
    mode = (callback.data or "").removeprefix(_CONSENT_PREFIX).partition(":")[0]
    if mode not in {"auto", "tarot", "love", "astro", "psy"}:
        await callback.answer()
        return
    data = await state.get_data()
    if (
        await state.get_state() != OnboardingStates.waiting_for_consent.state
        or data.get(DIRECT_MODE_KEY) != mode
        or callback.data != data.get(consent.PERSONAL_ACCEPT, f"{_CONSENT_PREFIX}{mode}")
        or data.get(_DETAILS_OPEN)
    ):
        await callback.answer("Эта кнопка уже неактуальна.")
        return
    question = data.get(PENDING_QUESTION_KEY)
    await _ensure_user(callback, onboarding)
    await onboarding.accept_consent(callback.from_user.id)
    if mode == "astro" and not question:
        await HoroscopeHandlers().start_from_menu(
            callback,
            state,
            onboarding,
            horoscope_questions.profiles,
            privacy_retention_days,
        )
        return
    await callback.answer()
    if not isinstance(callback.message, Message):
        return
    if isinstance(question, str) and question.strip():
        await _continue_pending_question(
            callback.message,
            callback.from_user.id,
            question,
            mode,
            state,
            onboarding,
            persona_readings,
            oracle_analytics,
            horoscope_questions,
            privacy_retention_days,
        )
        return
    await _open_mode(
        callback.message,
        callback.from_user.id,
        state,
        mode,
        onboarding,
        oracle_analytics,
    )


@router.callback_query(F.data.startswith(_ROUTE_PREFIX))
async def choose_personal_route(
    callback: CallbackQuery,
    state: FSMContext,
    onboarding: OnboardingService,
    persona_readings: PersonaReadings,
    oracle_analytics: OracleProductAnalytics | None = None,
) -> None:
    data = await state.get_data()
    mode, _, token = (callback.data or "").removeprefix(_ROUTE_PREFIX).partition(":")
    # Only drafts created before per-question buttons can have no token.
    question = data.get(PENDING_QUESTION_KEY)
    if token != data.get(_ROUTE_KEY, "") or (
        isinstance(question, str) and mode not in _route_options(question)
    ):
        await callback.answer("Эта кнопка уже неактуальна.")
        return
    await callback.answer()
    if not isinstance(callback.message, Message):
        return
    if (
        await state.get_state() != IntakeStates.waiting_for_conversation.state
        or SCOPE_CHOICE_KEY in data
        or data.get(DIRECT_MODE_KEY) in _DIRECT_PRACTICES
        or not await onboarding.analysis_allowed(callback.from_user.id)
    ):
        return
    if not isinstance(question, str) or not question.strip():
        await state.clear()
        await state.set_state(IntakeStates.waiting_for_conversation)
        await show_screen(
            callback.message,
            Scene.QUESTION,
            AUTO_PROMPT,
            reply_markup=_question_keyboard(),
            state=state,
        )
        return
    if mode == "astro":
        await ask_scope(callback.message, state, question, chosen=True)
        return
    choice = route_from_clarification(question, mode)
    if choice is None:
        return
    await _generate_routed_question(
        callback.message,
        callback.from_user.id,
        question,
        choice,
        state,
        onboarding,
        persona_readings,
        oracle_analytics,
    )


@router.callback_query(F.data.startswith(SCOPE_PREFIX))
async def choose_forecast_scope(
    callback: CallbackQuery,
    state: FSMContext,
    onboarding: OnboardingService,
    horoscope_questions: HoroscopeQuestionServices,
    persona_readings: PersonaReadings,
    oracle_analytics: OracleProductAnalytics | None = None,
) -> None:
    """Use only a choice offered for the active question, even after a worker restart."""
    token, _, topic = (callback.data or "").removeprefix(SCOPE_PREFIX).partition(":")
    data = await state.get_data()
    question = data.get(PENDING_QUESTION_KEY)
    alternatives = data.get("forecast_options")
    if (
        not isinstance(callback.message, Message)
        or await state.get_state() != IntakeStates.waiting_for_conversation.state
        or token != data.get(SCOPE_CHOICE_KEY)
        or not isinstance(question, str)
        or not isinstance(alternatives, list)
        or (
            topic not in SCOPES
            and (topic not in alternatives or topic in declined_practices(question))
        )
    ):
        await callback.answer("Эта кнопка уже неактуальна.")
        return
    if not await onboarding.analysis_allowed(callback.from_user.id):
        await state.clear()
        await callback.answer("Сначала примите условия в главном меню.")
        return
    await callback.answer()
    if topic in SCOPES:
        await HoroscopeHandlers().start_routed_question(
            callback.message,
            callback.from_user.id,
            state,
            onboarding,
            horoscope_questions,
            topic,
            question,
        )
        return
    choice = (
        route_from_clarification(question, topic)
        if topic == "reflection"
        else route_within_practice(question, topic)
    )
    if choice is not None:
        await _generate_routed_question(
            callback.message,
            callback.from_user.id,
            question,
            choice,
            state,
            onboarding,
            persona_readings,
            oracle_analytics,
        )


router.message.register(offer_reading_return, StateFilter(None), ReadingReturnFilter())


@router.message(StateFilter(None), HomeQuestionFilter())
@router.message(IntakeStates.waiting_for_conversation, ~F.text.lstrip().startswith("/"))
async def receive_personal_question(
    message: Message,
    state: FSMContext,
    onboarding: OnboardingService,
    persona_readings: PersonaReadings,
    privacy_retention_days: int,
    horoscope_questions: HoroscopeQuestionServices,
    oracle_analytics: OracleProductAnalytics | None = None,
    needs_home_hint: bool = False,
    needs_privacy_hint: bool = False,
) -> None:
    if message.from_user is None:
        return
    if needs_privacy_hint:
        await message.answer(PRIVACY_HINT)
        return
    if needs_home_hint:
        await show_screen(
            message,
            Scene.MAIN_MENU,
            HOME_HINT,
            reply_markup=keyboards.main_menu_keyboard(),
            state=state,
        )
        return
    question = _bounded_text(message)
    if question is None:
        await show_screen(
            message,
            Scene.QUESTION_ERROR,
            INVALID_QUESTION,
            reply_markup=_question_keyboard(),
            state=state,
        )
        return
    data = await state.get_data()
    # Route and calendar clarifications replace the intake state with a draft.
    # A question about remaining access must not replace that draft or use a preview.
    account_question = asks_remaining(question)
    if data.get(RESTORED_PREVIEW) or PENDING_QUESTION_KEY in data or account_question:
        hint = continuation_hint(question, message)
        if hint and hint not in (SMALL_TALK, WITHOUT_CONTEXT):
            await answer_continuation_hint(message, state, hint)
            return
        if hint or account_question or not accepts_question(message, home=False):
            await message.answer(
                "Это сообщение не потратило попытку. Напишите, что хотите разобрать."
            )
            return
    # Home always uses the automatic safety checks, even with a stale practice key.
    raw_mode = None if data.get(HOME_QUESTION) else data.get(DIRECT_MODE_KEY)
    mode = raw_mode if isinstance(raw_mode, str) and raw_mode in _DIRECT_PRACTICES else "auto"
    if mode in ("love", "psy", "auto"):
        hint = love_input_hint(question, message)
        if hint and (
            mode in ("love", "psy")
            or hint in (BOUNDARY_HINT, PRIVACY_HINT)
            or (hint == CANCEL_HINT and PENDING_QUESTION_KEY in data)
        ):
            await answer_love_hint(message, state, hint)
            return
    if (
        mode in ("psy", "auto")
        and not data.get(HOME_QUESTION)
        and not accepts_question(message, home=False)
    ):
        if mode == "psy":
            await message.answer(REFLECTION_HINT)
        return
    pending = data.get(PENDING_QUESTION_KEY)
    if (
        data.get(SCOPE_CHOICE_KEY)
        and isinstance(pending, str)
        and pending.strip()
        and (topic := period_reply(question))
    ):
        if not await onboarding.analysis_allowed(message.from_user.id):
            await state.clear()
            await message.answer("Сначала примите условия в главном меню.")
            return
        await HoroscopeHandlers().start_routed_question(
            message, message.from_user.id, state, onboarding, horoscope_questions, topic, pending
        )
        return
    # Resumed prompts and referrals may have reached the same input by other routes.
    direct = (
        (data.get(HOME_QUESTION) is True or raw_mode == mode)
        and SHARE_INTAKE_KEY not in data
        and PENDING_QUESTION_KEY not in data
    )
    with typed_question(message, QuestionOrigin.DIRECT if direct else QuestionOrigin.UNKNOWN):
        await _continue_pending_question(
            message,
            message.from_user.id,
            question,
            mode,
            state,
            onboarding,
            persona_readings,
            oracle_analytics,
            horoscope_questions,
            privacy_retention_days,
        )


async def _continue_pending_question(
    message: Message,
    telegram_user_id: int,
    question: str,
    mode: str,
    state: FSMContext,
    onboarding: OnboardingService,
    persona_readings: PersonaReadings,
    oracle_analytics: OracleProductAnalytics | None,
    horoscope_questions: HoroscopeQuestionServices,
    privacy_retention_days: int,
) -> None:
    if not await onboarding.analysis_allowed(telegram_user_id):
        await _ask_consent(message, state, privacy_retention_days, mode)
        await state.update_data({PENDING_QUESTION_KEY: question})
        return
    if mode in {*_DIRECT_PRACTICES, "astro"}:
        choice = route_within_practice(question, mode)
    else:
        choice = choose_route(question)
    if choice is None:
        return
    if choice.flow is HOROSCOPE_FLOW:
        if choice.topic == ASK_SCOPE:
            await ask_scope(message, state, question, chosen=mode == "astro")
        else:
            await HoroscopeHandlers().start_routed_question(
                message,
                telegram_user_id,
                state,
                onboarding,
                horoscope_questions,
                choice.topic,
                question,
            )
        return
    if mode == "auto" and choice.clarify:
        await state.set_data({PENDING_QUESTION_KEY: question, DIRECT_MODE_KEY: "auto"})
        await state.set_state(IntakeStates.waiting_for_conversation)
        token = consent.new_prompt_id()
        await state.update_data({_ROUTE_KEY: token})
        options = _route_options(question)
        prompt = ROUTE_CLARIFICATION
        if not options:
            prompt = "Других практик пока нет. Можно изменить вопрос или вернуться в меню."
        elif "work" not in options:
            prompt = "Как разобрать ваш вопрос? Повторять его не нужно."
        await show_screen(
            message,
            Scene.QUESTION,
            prompt,
            reply_markup=_route_clarification_keyboard(token, options),
            state=state,
        )
        return
    await _generate_routed_question(
        message,
        telegram_user_id,
        question,
        choice,
        state,
        onboarding,
        persona_readings,
        oracle_analytics,
        announce_route=should_announce_route(mode),
    )


async def _generate_routed_question(
    message: Message,
    telegram_user_id: int,
    question: str,
    choice: RouteChoice,
    state: FSMContext,
    onboarding: OnboardingService,
    persona_readings: PersonaReadings,
    oracle_analytics: OracleProductAnalytics | None,
    *,
    announce_route: bool = False,
) -> None:
    if not isinstance(choice.flow, PersonaFlow):
        raise ValueError("a birth-profile reading requires the astrology intake")
    # A consent or clarification button may resume text saved by an older release.
    if choice.flow.namespace in ("love", "psy") and (hint := love_input_hint(question)):
        await state.set_data({DIRECT_MODE_KEY: choice.flow.namespace})
        await state.set_state(IntakeStates.waiting_for_conversation)
        await answer_love_hint(message, state, hint)
        return
    await state.clear()
    await state.update_data(topic=choice.topic, question=question)
    await state.set_state(choice.flow.states.waiting_for_question)
    if announce_route:
        await message.answer(route_feedback(choice))
    if oracle_analytics is not None:
        user = await onboarding.current_user(telegram_user_id)
        if user is not None:
            await oracle_analytics.track(
                user.id,
                OracleProductEvent.PERSONA_SELECTED,
                {
                    "persona_code": choice.flow.persona_code,
                    "topic_code": choice.topic,
                },
            )
    await PersonaReadingHandlers(choice.flow)._generate_new(
        message,
        telegram_user_id,
        state,
        onboarding,
        persona_readings,
        context=None,
    )


async def _open_mode(
    message: Message,
    telegram_user_id: int,
    state: FSMContext,
    mode: str,
    onboarding: OnboardingService,
    oracle_analytics: OracleProductAnalytics | None,
) -> None:
    if mode == "psy":
        await PersonaReadingHandlers(MYSTICAL_PSYCHOLOGIST_FLOW).show_topics(message, state)
        return
    await state.clear()
    await state.update_data({DIRECT_MODE_KEY: mode})
    await state.set_state(IntakeStates.waiting_for_conversation)
    prompt = AUTO_PROMPT if mode == "auto" else _mechanic_prompt(mode)
    await show_screen(
        message,
        Scene.QUESTION,
        prompt,
        reply_markup=_question_keyboard(),
        state=state,
    )


async def _ensure_user(callback: CallbackQuery, onboarding: OnboardingService) -> None:
    if await onboarding.current_user(callback.from_user.id) is not None:
        return
    user = callback.from_user
    await onboarding.start(
        TelegramIdentity(
            telegram_user_id=user.id,
            username=user.username,
            first_name=user.first_name,
            language=user.language_code,
        )
    )


async def _ask_consent(
    message: Message,
    state: FSMContext,
    privacy_retention_days: int,
    mode: str,
) -> None:
    await state.clear()
    await state.update_data({DIRECT_MODE_KEY: mode})
    await state.set_state(OnboardingStates.waiting_for_consent)
    await show_screen(
        message,
        Scene.ONBOARDING_CONSENT,
        texts.CONSENT.format(days=privacy_retention_days),
        reply_markup=_consent_keyboard(await consent.issue_personal_accept(state, mode)),
        state=state,
    )


def _consent_keyboard(action: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="Принять и продолжить",
                    callback_data=action,
                )
            ],
            [InlineKeyboardButton(text="Подробнее", callback_data=CONSENT_DETAILS)],
            [InlineKeyboardButton(text="← Назад в меню", callback_data="menu:home")],
        ]
    )


def _route_options(question: str) -> dict[str, str]:
    """Validate resumed callbacks against the same choices as the visible keyboard."""
    declined = declined_practices(question)
    if "tarot" in declined:
        options = {
            "reflection": "🌙 Внутренний разбор",
            "love": "💞 Любовный оракул",
            "astro": "🪐 Личный гороскоп",
        }
    else:
        options = {
            "love": "💞 Личные отношения",
            "reflection": "🌙 О себе и состоянии",
            "work": "🧭 Работа или выбор",
        }
    return {mode: label for mode, label in options.items() if mode not in declined}


def _route_clarification_keyboard(token: str, options: dict[str, str]) -> InlineKeyboardMarkup:
    rows = [
        [InlineKeyboardButton(text=label, callback_data=f"{_ROUTE_PREFIX}{mode}:{token}")]
        for mode, label in options.items()
    ]
    rows.append([InlineKeyboardButton(text="← В главное меню", callback_data="menu:home")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _question_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="← В главное меню", callback_data="menu:home")],
        ]
    )


def _mechanic_prompt(mode: str) -> str:
    if mode == "tarot":
        return (
            "🔮 <b>Таро</b>\n\n"
            "Напишите, что хотите понять. Я подберу расклад из пяти карт под ваш вопрос.\n\n"
            "«Мы стали реже общаться. Что нас сближает, а что отдаляет?»\n"
            "«Остаться в своём городе или переехать? Что даёт каждый вариант?»\n\n"
            "Если выбираете между двумя путями, назовите оба в том же сообщении."
        )
    return (
        "💞 <b>Любовный оракул</b>\n\n"
        "Что между вами происходит? Напишите своими словами, без имён и контактов.\n\n"
        "«Он тепло отвечает, но первой всегда пишу я. Есть ли взаимность?»\n"
        "«Она предложила встретиться. Как ответить?»\n\n"
        "Если хотите понять, что изменилось, добавьте, как было раньше и что произошло сейчас."
    )


def _bounded_text(message: Message) -> str | None:
    if message.text is None:
        return None
    value = message.text.strip()
    if not value or len(value) > QUESTION_LIMIT:
        return None
    return value
