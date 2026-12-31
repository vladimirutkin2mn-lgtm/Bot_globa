"""Continue a manual story without turning model interpretations into user facts."""

from collections.abc import Sequence
from html import escape
from uuid import UUID
from zoneinfo import ZoneInfo

from aiogram import F, Router
from aiogram.enums import ChatType
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, Message

from app.bot.horoscope_flow import HOROSCOPE_FLOW, history_label
from app.bot.persona_flows import LOVE_ORACLE_FLOW, MYSTICAL_PSYCHOLOGIST_FLOW, TAROT_FLOW
from app.bot.reading_followup_handlers import offer_new_reading, show_followup_question
from app.bot.reading_story_context import STORY_QUESTION_PREFIX, parse_story_question
from app.bot.reading_story_handlers import _show_story
from app.bot.reading_story_keyboards import story_continuation_cancel_keyboard
from app.bot.reading_update import session_ended
from app.bot.scene_media import Scene
from app.bot.screen import show_screen
from app.domain.reading_history import ReadingHistoryChoice
from app.services.onboarding import OnboardingService
from app.services.reading_followup import ReadingFollowUpService, ReadingFollowUpStatus
from app.services.reading_history import ReadingHistoryService
from app.services.reading_service import ReadingService
from app.services.reading_session import inspect_for_display
from app.services.reading_story import ReadingStoryNotFoundError, ReadingStoryService

router = Router(name="reading-story-continuation")

_NOT_ONBOARDED = "Сначала отправьте /start."
_STALE = "Эта история уже недоступна. Откройте «Мои разборы» заново."
_EMPTY = "Сначала добавьте в историю хотя бы один готовый разбор."
_PROCESSING = "По этому разбору уже готовится уточнение. Откройте историю чуть позже."
_CONTINUATION_FLOWS = {
    flow.persona_code: flow
    for flow in (TAROT_FLOW, LOVE_ORACLE_FLOW, MYSTICAL_PSYCHOLOGIST_FLOW, HOROSCOPE_FLOW)
}


@router.callback_query(F.data.startswith(STORY_QUESTION_PREFIX))
@router.callback_query(F.data.startswith("stories:continue:"))
async def continue_story(
    callback: CallbackQuery,
    state: FSMContext,
    onboarding: OnboardingService,
    reading_stories: ReadingStoryService,
    reading_history: ReadingHistoryService,
    reading_followups: ReadingFollowUpService,
    reading_service: ReadingService | None = None,
) -> None:
    await callback.answer()
    if (
        not isinstance(callback.message, Message)
        or callback.message.chat.type != ChatType.PRIVATE
        or callback.message.chat.id != callback.from_user.id
    ):
        return
    target = parse_story_question(callback.data)
    story_id = target[0] if target else _parse_uuid(callback.data, "stories:continue:")
    user = await onboarding.current_user(callback.from_user.id)
    if story_id is None or user is None or user.privacy_status != "active":
        await callback.message.answer(_NOT_ONBOARDED if user is None else _STALE)
        return
    try:
        story = await reading_stories.get(user.id, story_id)
    except ReadingStoryNotFoundError:
        await callback.message.answer(_STALE)
        return
    metadata = await reading_history.ready_metadata(user.id, story.reading_ids)
    if not metadata:
        await callback.message.answer(_EMPTY)
        return
    # An old folder-only callback cannot identify the intended reading after another link.
    anchor = _selected_anchor(metadata, target[1] if target else None)
    if anchor is None or anchor.status != "full_ready":
        await state.clear()
        try:
            await _show_story(
                callback.message,
                user.id,
                story.id,
                0,
                state,
                reading_stories,
                reading_history,
                reading_followups,
            )
        except ReadingStoryNotFoundError:
            await callback.message.answer(_STALE)
        return
    context = _continuation_context(story.title, anchor)
    followup = await inspect_for_display(reading_followups, anchor.reading_id, user.id)
    if followup is None:
        await state.clear()
        await callback.message.answer(
            "Не удалось проверить уточнения. Откройте разбор в истории и попробуйте ещё раз.",
            reply_markup=story_continuation_cancel_keyboard(story.id),
        )
        return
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
        await show_followup_question(
            callback.message,
            state,
            anchor.reading_id,
            followup,
            story_id=story.id,
            story_context=context,
        )
        return

    await state.clear()
    if session_ended(followup):
        await offer_new_reading(
            callback.message,
            state,
            anchor.reading_id,
            followup,
            user.id,
            reading_service,
            reading_history=reading_history,
            story_id=story.id,
        )
    else:
        await callback.message.answer(
            "Откройте нужный разбор в «Моих разборах».",
            reply_markup=story_continuation_cancel_keyboard(story.id),
        )


def _selected_anchor(
    metadata: Sequence[ReadingHistoryChoice], selected: UUID | None
) -> ReadingHistoryChoice | None:
    if selected is not None:
        return next((item for item in metadata if item.reading_id == selected), None)
    # Even a folder with a single item may have been edited since the old button was sent.
    return None


def _continuation_context(story_title: str, anchor: ReadingHistoryChoice) -> str:
    flow = _CONTINUATION_FLOWS.get(anchor.persona_code)
    if anchor.persona_code == HOROSCOPE_FLOW.persona_code:
        label = history_label(anchor.topic, anchor.created_at)
    else:
        topic_label = flow.topic_labels.get(anchor.topic) if flow is not None else None
        created = anchor.created_at.astimezone(ZoneInfo("Europe/Moscow"))
        label = f"{topic_label or 'Разбор'} · {created:%d.%m.%Y %H:%M} МСК"
    return f"Продолжаем историю «{escape(story_title)}».\nВыбранный разбор — {escape(label)}."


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
