"""Continue a manual story without turning model interpretations into user facts."""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from html import escape
from uuid import UUID

from aiogram import F, Router
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State
from aiogram.types import CallbackQuery, Message

from app.bot import horoscope_intent
from app.bot.consent import ensure_consent
from app.bot.horoscope_flow import HOROSCOPE_FLOW, history_label, history_scope
from app.bot.horoscope_handlers import HoroscopeHandlers
from app.bot.persona_flows import LOVE_ORACLE_FLOW, MYSTICAL_PSYCHOLOGIST_FLOW, TAROT_FLOW
from app.bot.reading_followup_handlers import show_followup_question
from app.bot.reading_story_context import STORY_CONTINUATION_ID_KEY
from app.bot.reading_story_keyboards import story_continuation_cancel_keyboard
from app.bot.scene_media import Scene
from app.bot.screen import show_screen
from app.domain.reading_history import ReadingHistoryChoice
from app.services.birth_profile import BirthProfileService
from app.services.onboarding import OnboardingService
from app.services.reading_followup import ReadingFollowUpService, ReadingFollowUpStatus
from app.services.reading_history import ReadingHistoryService
from app.services.reading_story import ReadingStoryNotFoundError, ReadingStoryService

router = Router(name="reading-story-continuation")

_NOT_ONBOARDED = "Сначала отправьте /start."
_STALE = "Эта история уже недоступна. Откройте «Мои разборы» заново."
_EMPTY = "Сначала добавьте в историю хотя бы один готовый разбор."
_PROCESSING = "По последнему разбору уже готовится уточнение. Откройте историю чуть позже."
_NEW_SESSION_PROMPT = (
    "{context}\n\n"
    "Что изменилось с прошлого разбора? Напишите одним сообщением.\n\n"
    "Последний сеанс уже закончился, поэтому Numa сделает новый отдельный разбор. "
    "Если понадобится полный доступ, он расходуется отдельно. После результата разбор можно "
    "добавить к этой истории."
)
_UNSUPPORTED = "Этот старый тип разбора пока нельзя продолжить автоматически."


@dataclass(frozen=True, slots=True)
class _ContinuationFlow:
    question_state: State
    topic_labels: Mapping[str, str]


_CONTINUATION_FLOWS = {
    TAROT_FLOW.persona_code: _ContinuationFlow(
        TAROT_FLOW.states.waiting_for_question,
        TAROT_FLOW.topic_labels,
    ),
    LOVE_ORACLE_FLOW.persona_code: _ContinuationFlow(
        LOVE_ORACLE_FLOW.states.waiting_for_question,
        LOVE_ORACLE_FLOW.topic_labels,
    ),
    MYSTICAL_PSYCHOLOGIST_FLOW.persona_code: _ContinuationFlow(
        MYSTICAL_PSYCHOLOGIST_FLOW.states.waiting_for_question,
        MYSTICAL_PSYCHOLOGIST_FLOW.topic_labels,
    ),
    HOROSCOPE_FLOW.persona_code: _ContinuationFlow(
        HOROSCOPE_FLOW.states.waiting_for_question,
        HOROSCOPE_FLOW.topic_labels,
    ),
}


@router.callback_query(F.data.startswith("stories:continue:"))
async def continue_story(
    callback: CallbackQuery,
    state: FSMContext,
    onboarding: OnboardingService,
    reading_stories: ReadingStoryService,
    reading_history: ReadingHistoryService,
    reading_followups: ReadingFollowUpService,
    birth_profile_service: BirthProfileService,
    privacy_retention_days: int,
) -> None:
    await callback.answer()
    if not isinstance(callback.message, Message):
        return
    story_id = _parse_uuid(callback.data, "stories:continue:")
    user = await onboarding.current_user(callback.from_user.id)
    if story_id is None or user is None:
        await callback.message.answer(_NOT_ONBOARDED if user is None else _STALE)
        return
    try:
        story = await reading_stories.get(user.id, story_id)
    except ReadingStoryNotFoundError:
        await callback.message.answer(_STALE)
        return
    metadata = await reading_history.ready_metadata(user.id, story.reading_ids)
    anchor = _latest_anchor(metadata)
    if anchor is None:
        await callback.message.answer(_EMPTY)
        return
    context = _continuation_context(story.title, anchor)
    followup = await reading_followups.inspect(anchor.reading_id, user.id)
    if followup.status is ReadingFollowUpStatus.PROCESSING:
        await state.clear()
        await show_screen(
            callback.message,
            Scene.FOLLOW_UP_GENERATING,
            _PROCESSING,
            reply_markup=story_continuation_cancel_keyboard(story.id),
            state=state,
        )
        return
    if _has_included_followup(followup.status, followup.remaining_questions):
        if user.privacy_status != "active":
            await state.clear()
            await callback.message.answer(_STALE)
            return
        await show_followup_question(
            callback.message,
            state,
            anchor.reading_id,
            followup,
            story_id=story.id,
            story_context=context,
        )
        return

    flow = _CONTINUATION_FLOWS.get(anchor.persona_code)
    astrology = anchor.persona_code == HOROSCOPE_FLOW.persona_code
    topic = history_scope(anchor.topic) if astrology else anchor.topic
    if flow is None or topic is None or topic not in flow.topic_labels:
        await callback.message.answer(_UNSUPPORTED)
        return
    if astrology:
        await state.clear()
        await horoscope_intent.remember_story_intent(state, story.id, topic)
        if not await ensure_consent(
            callback.message,
            callback.from_user.id,
            state,
            onboarding,
            privacy_retention_days,
            destination=HOROSCOPE_FLOW.namespace,
        ):
            return
        if not await HoroscopeHandlers().ensure_birth_profile(
            callback.message, state, birth_profile_service, user.id
        ):
            return

    await state.clear()
    await state.update_data(
        {
            "topic": topic,
            STORY_CONTINUATION_ID_KEY: str(story.id),
        }
    )
    await state.set_state(flow.question_state)
    await show_screen(
        callback.message,
        Scene.QUESTION,
        _NEW_SESSION_PROMPT.format(context=context),
        reply_markup=story_continuation_cancel_keyboard(story.id),
        state=state,
    )


def _latest_anchor(metadata: Sequence[ReadingHistoryChoice]) -> ReadingHistoryChoice | None:
    """Use chronology, not story insertion order, as the continuation anchor."""

    if not metadata:
        return None
    return max(metadata, key=lambda item: (item.created_at, item.reading_id.int))


def _continuation_context(story_title: str, anchor: ReadingHistoryChoice) -> str:
    flow = _CONTINUATION_FLOWS.get(anchor.persona_code)
    if anchor.persona_code == HOROSCOPE_FLOW.persona_code:
        label = history_label(anchor.topic, anchor.created_at)
    else:
        topic_label = flow.topic_labels.get(anchor.topic) if flow is not None else None
        label = f"{topic_label or 'Разбор'} · {anchor.created_at:%d.%m.%Y}"
    return f"Продолжаем историю «{escape(story_title)}».\nОпорный разбор: {escape(label)}."


def _has_included_followup(status: ReadingFollowUpStatus, remaining_questions: int) -> bool:
    if remaining_questions <= 0:
        return False
    return status in {
        ReadingFollowUpStatus.READY,
        ReadingFollowUpStatus.COMPLETED,
        ReadingFollowUpStatus.CORRUPTED_HISTORY,
    }


def _parse_uuid(data: str | None, prefix: str) -> UUID | None:
    raw = data or ""
    if not raw.startswith(prefix):
        return None
    try:
        return UUID(raw.removeprefix(prefix))
    except ValueError:
        return None
