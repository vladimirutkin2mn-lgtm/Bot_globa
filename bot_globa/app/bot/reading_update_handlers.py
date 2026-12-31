"""Explicit start of a separate reading after an included session ends."""

from uuid import UUID

from aiogram import F, Router
from aiogram.enums import ChatType
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, Message

from app.bot import horoscope_intent
from app.bot.consent import ensure_consent
from app.bot.horoscope_flow import HOROSCOPE_FLOW, history_scope
from app.bot.horoscope_handlers import HoroscopeHandlers, HoroscopeQuestionServices
from app.bot.love_intake import CANCEL_HINT, answer_love_hint, love_input_hint
from app.bot.persona_flows import MVP_READING_FLOWS
from app.bot.persona_handlers import PersonaReadingHandlers, PersonaReadings
from app.bot.reading_continuation_input import (
    SMALL_TALK,
    WITHOUT_CONTEXT,
    answer_continuation_hint,
    asks_remaining,
    continuation_hint,
)
from app.bot.reading_story_context import STORY_CONTINUATION_ID_KEY, continuation_story_id
from app.bot.reading_update import (
    STALE_UPDATE,
    UPDATE_DEADLINE,
    UPDATE_MODE,
    UPDATE_NONCE,
    UPDATE_PREFIX,
    UPDATE_SOURCE,
    UPDATE_TIME_NOTE,
    back_to_readings,
    prepare_choice,
    prompt_for_change,
    session_ended,
    update_source,
)
from app.bot.states import ReadingUpdateStates
from app.domain.reading_history import ReadingHistoryChoice
from app.services.birth_profile import BirthProfileService
from app.services.onboarding import OnboardingService
from app.services.reading_followup import ReadingFollowUpService
from app.services.reading_history import ReadingHistoryService
from app.services.reading_service import ReadingService
from app.services.reading_story import ReadingStoryNotFoundError, ReadingStoryService

router = Router(name="reading-update")
_PERSONAS = {flow.persona_code: flow for flow in MVP_READING_FLOWS}
_FLOWS = {**_PERSONAS, HOROSCOPE_FLOW.persona_code: HOROSCOPE_FLOW}


async def _selected(
    reading_id: UUID,
    story_id: UUID | None,
    user_id: UUID,
    reading_history: ReadingHistoryService,
    reading_followups: ReadingFollowUpService,
    reading_stories: ReadingStoryService,
) -> ReadingHistoryChoice | None:
    if story_id is not None:
        try:
            story = await reading_stories.get(user_id, story_id)
        except ReadingStoryNotFoundError:
            return None
        if reading_id not in story.reading_ids:
            return None
    rows = await reading_history.ready_metadata(user_id, (reading_id,))
    if len(rows) != 1 or rows[0].reading_id != reading_id or rows[0].status != "full_ready":
        return None
    if not session_ended(await reading_followups.inspect(reading_id, user_id)):
        return None
    return rows[0]


def _topic(row: ReadingHistoryChoice) -> str | None:
    flow = _FLOWS.get(row.persona_code)
    topic = history_scope(row.topic) if flow is HOROSCOPE_FLOW else row.topic
    return topic if flow and topic in flow.topic_labels else None


@router.callback_query(F.data.startswith(UPDATE_PREFIX))
async def choose_update(
    callback: CallbackQuery,
    state: FSMContext,
    onboarding: OnboardingService,
    reading_history: ReadingHistoryService,
    reading_followups: ReadingFollowUpService,
    reading_stories: ReadingStoryService,
    reading_service: ReadingService,
    birth_profile_service: BirthProfileService,
    privacy_retention_days: int,
) -> None:
    message = callback.message
    if (
        not isinstance(message, Message)
        or message.chat.type != ChatType.PRIVATE
        or message.chat.id != callback.from_user.id
    ):
        await callback.answer()
        return
    data = await state.get_data()
    token = data.get(UPDATE_NONCE)
    mode, _, received = (callback.data or "").removeprefix(UPDATE_PREFIX).partition(":")
    rid = update_source(data)
    if (
        await state.get_state() != ReadingUpdateStates.choosing.state
        or not token
        or received != token
        or mode not in ("with", "fresh")
        or (mode == "with" and data.get("can_include") is not True)
    ):
        await callback.answer(STALE_UPDATE, show_alert=True)
        return
    await callback.answer()
    await state.clear()
    user = await onboarding.current_user(callback.from_user.id)
    story_id = continuation_story_id(data)
    if not user or user.privacy_status != "active" or rid is None:
        await message.answer(STALE_UPDATE, reply_markup=back_to_readings())
        return
    row = await _selected(
        rid, story_id, user.id, reading_history, reading_followups, reading_stories
    )
    if row is None or (topic := _topic(row)) is None:
        await message.answer(STALE_UPDATE, reply_markup=back_to_readings())
        return
    if mode == "with" and not await reading_service.can_continue_from(rid, user.id):
        await _unavailable(message, state, rid, story_id)
        return
    pending: dict[str, object] = {
        UPDATE_SOURCE: str(rid),
        UPDATE_MODE: mode,
        UPDATE_DEADLINE: data[UPDATE_DEADLINE],
        "topic": topic,
    }
    if story_id is not None:
        pending[STORY_CONTINUATION_ID_KEY] = str(story_id)
    flow = _FLOWS[row.persona_code]
    if flow is HOROSCOPE_FLOW:
        pending[horoscope_intent.PENDING_HOROSCOPE_INTENT_KEY] = horoscope_intent.UPDATE_INTENT
    await state.set_data(pending)
    if not await ensure_consent(
        message,
        callback.from_user.id,
        state,
        onboarding,
        privacy_retention_days,
        destination=flow.namespace,
    ):
        return
    if flow is HOROSCOPE_FLOW and not await HoroscopeHandlers().ensure_birth_profile(
        message, state, birth_profile_service, user.id
    ):
        return
    await prompt_for_change(message, state)


async def _unavailable(
    message: Message, state: FSMContext, rid: UUID, story_id: UUID | None
) -> None:
    await state.clear()
    data, keyboard = prepare_choice(rid, story_id, can_include=False)
    await message.answer(
        "Прошлый вопрос уже недоступен. Разбор не начат, ничего не списано. "
        f"Можно начать без него. {UPDATE_TIME_NOTE}",
        reply_markup=keyboard,
    )
    await state.set_data(data)
    await state.set_state(ReadingUpdateStates.choosing)


@router.message(ReadingUpdateStates.choosing, ~F.text.startswith("/"))
async def remind_choice(message: Message, state: FSMContext) -> None:
    if (
        message.from_user is None
        or message.chat.type != ChatType.PRIVATE
        or message.chat.id != message.from_user.id
    ):
        return
    if love_input_hint(message.text or "", message) == CANCEL_HINT:
        await answer_love_hint(message, state, CANCEL_HINT)
        return
    if update_source(await state.get_data()) is None:
        await state.clear()
        await message.answer(STALE_UPDATE, reply_markup=back_to_readings())
        return
    await message.answer(
        "Сначала выберите выше, как начать новый разбор. Сообщение не использовано."
    )


@router.message(ReadingUpdateStates.waiting_for_change, ~F.text.startswith("/"))
async def receive_change(
    message: Message,
    state: FSMContext,
    onboarding: OnboardingService,
    reading_history: ReadingHistoryService,
    reading_followups: ReadingFollowUpService,
    reading_stories: ReadingStoryService,
    reading_service: ReadingService,
    persona_readings: PersonaReadings,
    horoscope_questions: HoroscopeQuestionServices,
    privacy_retention_days: int,
) -> None:
    if (
        message.from_user is None
        or message.chat.type != ChatType.PRIVATE
        or message.chat.id != message.from_user.id
    ):
        return
    data = await state.get_data()
    user = await onboarding.current_user(message.from_user.id)
    rid, mode, story_id = update_source(data), data.get(UPDATE_MODE), continuation_story_id(data)
    if not user or user.privacy_status != "active" or rid is None or mode not in ("with", "fresh"):
        await state.clear()
        await message.answer(STALE_UPDATE, reply_markup=back_to_readings())
        return
    row = await _selected(
        rid, story_id, user.id, reading_history, reading_followups, reading_stories
    )
    if row is None or _topic(row) is None or _topic(row) != data.get("topic"):
        await state.clear()
        await message.answer(STALE_UPDATE, reply_markup=back_to_readings())
        return
    # Reject forwarding/contact metadata before normalizing the Telegram message.
    hint = continuation_hint(message.text or "", message)
    if hint:
        if hint == WITHOUT_CONTEXT:
            await state.update_data({UPDATE_MODE: "fresh"})
            await prompt_for_change(message, state)
        elif hint == SMALL_TALK:
            await message.answer("Новый разбор не начат. Опишите, что изменилось.")
        else:
            await answer_continuation_hint(message, state, hint)
        return
    if asks_remaining(message.text or ""):
        await message.answer("В прошлом сеансе уточнения уже недоступны. Новый разбор не начат.")
        return
    source = rid if mode == "with" else None
    if source is not None and not await reading_service.can_continue_from(source, user.id):
        await _unavailable(message, state, rid, story_id)
        return
    flow = _FLOWS[row.persona_code]
    if flow is HOROSCOPE_FLOW:
        await HoroscopeHandlers().receive_question(
            message,
            state,
            onboarding,
            horoscope_questions.use_case,
            horoscope_questions.renderer,
            horoscope_questions.price_label,
            privacy_retention_days,
            horoscope_questions.memory,
            continuation_reading_id=source,
        )
    else:
        await PersonaReadingHandlers(_PERSONAS[row.persona_code]).receive_question(
            message,
            state,
            onboarding,
            persona_readings,
            privacy_retention_days,
            continuation_reading_id=source,
        )
