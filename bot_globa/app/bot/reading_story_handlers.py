"""Chronological reading history, with optional user-managed folders."""

import logging
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from html import escape
from uuid import UUID
from zoneinfo import ZoneInfo

from aiogram import F, Router
from aiogram.enums import ChatType
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, Message

from app.bot import texts
from app.bot.horoscope_flow import HOROSCOPE_FLOW, history_label
from app.bot.persona_flows import LOVE_ORACLE_FLOW, MYSTICAL_PSYCHOLOGIST_FLOW, TAROT_FLOW
from app.bot.reading_story_context import (
    STORY_PICK_PREFIX,
    STORY_UNLINK_PREFIX,
    parse_story_pick,
    parse_story_unlink,
)
from app.bot.reading_story_keyboards import (
    StoryReadingButton,
    stories_hub_keyboard,
    story_add_readings_keyboard,
    story_all_readings_keyboard,
    story_delete_confirmation_keyboard,
    story_detail_keyboard,
    story_folders_keyboard,
    story_title_cancel_keyboard,
)
from app.bot.reading_update import back_to_readings
from app.bot.scene_media import Scene
from app.bot.screen import show_screen
from app.bot.states import ReadingStoryStates
from app.domain.reading_history import ReadingHistoryChoice
from app.services.onboarding import OnboardingService
from app.services.reading_followup import ReadingFollowUpService, ReadingFollowUpStatus
from app.services.reading_history import ReadingHistoryService
from app.services.reading_story import (
    ReadingStoryNotFoundError,
    ReadingStoryReadingError,
    ReadingStoryService,
    ReadingStoryTitleError,
)

logger = logging.getLogger(__name__)
router = Router(name="reading-stories")

_PAGE_SIZE = 6
_DISPLAY_ZONE = ZoneInfo("Europe/Moscow")
_TITLE_MODE_KEY = "reading_story_title_mode"
_TITLE_STORY_KEY = "reading_story_title_id"
_ADD_STORY_KEY = "reading_story_add_id"
_NOT_ONBOARDED = "Сначала отправьте /start."
_STALE = "Эта история уже недоступна. Откройте «Мои разборы» заново."


@dataclass(frozen=True, slots=True)
class _FlowMeta:
    namespace: str
    emoji: str
    topic_labels: Mapping[str, str]
    fallback: str


_FLOW_META = {
    TAROT_FLOW.persona_code: _FlowMeta(
        TAROT_FLOW.namespace,
        "🔮",
        TAROT_FLOW.topic_labels,
        TAROT_FLOW.texts.history_fallback,
    ),
    LOVE_ORACLE_FLOW.persona_code: _FlowMeta(
        LOVE_ORACLE_FLOW.namespace,
        "💞",
        LOVE_ORACLE_FLOW.topic_labels,
        LOVE_ORACLE_FLOW.texts.history_fallback,
    ),
    MYSTICAL_PSYCHOLOGIST_FLOW.persona_code: _FlowMeta(
        MYSTICAL_PSYCHOLOGIST_FLOW.namespace,
        "🌙",
        MYSTICAL_PSYCHOLOGIST_FLOW.topic_labels,
        MYSTICAL_PSYCHOLOGIST_FLOW.texts.history_fallback,
    ),
    HOROSCOPE_FLOW.persona_code: _FlowMeta(
        HOROSCOPE_FLOW.namespace,
        "🪐",
        HOROSCOPE_FLOW.topic_labels,
        HOROSCOPE_FLOW.texts.history_fallback,
    ),
}


def _private_message(callback: CallbackQuery) -> Message | None:
    message = callback.message
    if (
        isinstance(message, Message)
        and message.chat.type == ChatType.PRIVATE
        and message.chat.id == callback.from_user.id
    ):
        return message
    return None


def _page_number(data: str | None, prefix: str) -> int | None:
    if data is None or not data.startswith(prefix):
        return None
    value = data.removeprefix(prefix)
    # Reject forged offsets before they reach the database.
    if not (1 <= len(value) <= 7 and value.isascii() and value.isdecimal()):
        return None
    return int(value)


@router.callback_query(F.data == "menu:readings")
@router.callback_query(F.data.startswith("stories:page:"))
async def stories_home(
    callback: CallbackQuery,
    state: FSMContext,
    onboarding: OnboardingService,
    reading_stories: ReadingStoryService,
    reading_history: ReadingHistoryService,
    reading_followups: ReadingFollowUpService,
) -> None:
    await callback.answer()
    message = _private_message(callback)
    if message is None:
        return
    page = 0 if callback.data == "menu:readings" else _page_number(callback.data, "stories:page:")
    if page is None:
        await message.answer("Откройте «Мои разборы» заново.")
        return
    await _show_hub(
        message,
        callback.from_user.id,
        state,
        onboarding,
        reading_stories,
        reading_history,
        reading_followups,
        page=page,
    )


@router.callback_query(F.data.startswith("stories:folders:"))
async def story_folders(
    callback: CallbackQuery,
    state: FSMContext,
    onboarding: OnboardingService,
    reading_stories: ReadingStoryService,
) -> None:
    await callback.answer()
    message = _private_message(callback)
    if message is None:
        return
    await state.clear()
    page = _page_number(callback.data, "stories:folders:")
    user = await onboarding.current_user(callback.from_user.id)
    if page is None or user is None or user.privacy_status != "active":
        await message.answer(_STALE)
        return
    stories = await reading_stories.list_for_user(user.id)
    page = min(page, max(0, len(stories) - 1) // _PAGE_SIZE)
    start = page * _PAGE_SIZE
    await show_screen(
        message,
        Scene.HISTORY,
        "📖 Мои истории\n\nВы сами выбираете, какие разборы объединить по теме.",
        reply_markup=story_folders_keyboard(
            stories[start : start + _PAGE_SIZE],
            page=page,
            has_next=start + _PAGE_SIZE < len(stories),
        ),
        state=state,
    )


@router.callback_query(F.data == "stories:all")
async def all_readings(callback: CallbackQuery, state: FSMContext) -> None:
    await callback.answer()
    await state.clear()
    if isinstance(callback.message, Message):
        await show_screen(
            callback.message,
            Scene.HISTORY,
            texts.READINGS_MENU,
            reply_markup=story_all_readings_keyboard(),
            state=state,
        )


@router.callback_query(F.data == "stories:create")
async def begin_story_create(
    callback: CallbackQuery,
    state: FSMContext,
    onboarding: OnboardingService,
) -> None:
    await callback.answer()
    if not isinstance(callback.message, Message):
        return
    if await onboarding.current_user(callback.from_user.id) is None:
        await callback.message.answer(_NOT_ONBOARDED)
        return
    await state.clear()
    await state.update_data({_TITLE_MODE_KEY: "create"})
    await state.set_state(ReadingStoryStates.waiting_for_title)
    await show_screen(
        callback.message,
        Scene.HISTORY,
        "Как назвать историю?\n\nНапример: «Новая работа», «Отношения» или «Переезд». "
        "Название увидите только вы.",
        reply_markup=story_title_cancel_keyboard(),
        state=state,
    )


@router.callback_query(F.data.startswith("stories:rename:"))
async def begin_story_rename(
    callback: CallbackQuery,
    state: FSMContext,
    onboarding: OnboardingService,
    reading_stories: ReadingStoryService,
) -> None:
    await callback.answer()
    if not isinstance(callback.message, Message):
        return
    story_id = _parse_uuid(callback.data, "stories:rename:")
    user = await onboarding.current_user(callback.from_user.id)
    if story_id is None or user is None:
        await callback.message.answer(_STALE)
        return
    try:
        story = await reading_stories.get(user.id, story_id)
    except ReadingStoryNotFoundError:
        await callback.message.answer(_STALE)
        return
    await state.clear()
    await state.update_data({_TITLE_MODE_KEY: "rename", _TITLE_STORY_KEY: str(story.id)})
    await state.set_state(ReadingStoryStates.waiting_for_title)
    await show_screen(
        callback.message,
        Scene.HISTORY,
        f"Новое название для «{escape(story.title)}»\n\nОтправьте его одним сообщением.",
        reply_markup=story_title_cancel_keyboard(story.id),
        state=state,
    )


@router.message(ReadingStoryStates.waiting_for_title)
async def save_story_title(
    message: Message,
    state: FSMContext,
    onboarding: OnboardingService,
    reading_stories: ReadingStoryService,
    reading_history: ReadingHistoryService,
    reading_followups: ReadingFollowUpService,
) -> None:
    if message.from_user is None:
        return
    user = await onboarding.current_user(message.from_user.id)
    if user is None:
        await state.clear()
        await message.answer(_NOT_ONBOARDED)
        return
    data = await state.get_data()
    mode = data.get(_TITLE_MODE_KEY)
    story_id = _uuid_value(data.get(_TITLE_STORY_KEY))
    title = message.text or ""
    try:
        if mode == "create":
            story = await reading_stories.create(user.id, title)
        elif mode == "rename" and story_id is not None:
            story = await reading_stories.rename(user.id, story_id, title)
        else:
            await state.clear()
            await _show_hub(
                message,
                message.from_user.id,
                state,
                onboarding,
                reading_stories,
                reading_history,
                reading_followups,
            )
            return
    except ReadingStoryTitleError:
        await show_screen(
            message,
            Scene.HISTORY,
            "Название должно быть непустым и не длиннее 120 символов. Попробуйте ещё раз.",
            reply_markup=story_title_cancel_keyboard(story_id),
            state=state,
        )
        return
    except ReadingStoryNotFoundError:
        await state.clear()
        await message.answer(_STALE)
        await _show_hub(
            message,
            message.from_user.id,
            state,
            onboarding,
            reading_stories,
            reading_history,
            reading_followups,
        )
        return
    await state.clear()
    await _show_story(
        message,
        user.id,
        story.id,
        0,
        state,
        reading_stories,
        reading_history,
        reading_followups,
    )


@router.callback_query(F.data.startswith("stories:open:"))
async def open_story(
    callback: CallbackQuery,
    state: FSMContext,
    onboarding: OnboardingService,
    reading_stories: ReadingStoryService,
    reading_history: ReadingHistoryService,
    reading_followups: ReadingFollowUpService,
) -> None:
    await callback.answer()
    message = _private_message(callback)
    if message is None:
        return
    parsed = _parse_story_page(callback.data, "stories:open:")
    user = await onboarding.current_user(callback.from_user.id)
    if parsed is None or user is None or user.privacy_status != "active":
        await message.answer(_STALE)
        return
    story_id, page = parsed
    try:
        await state.clear()
        await _show_story(
            message,
            user.id,
            story_id,
            page,
            state,
            reading_stories,
            reading_history,
            reading_followups,
        )
    except ReadingStoryNotFoundError:
        await message.answer(_STALE)
        await _show_hub(
            message,
            callback.from_user.id,
            state,
            onboarding,
            reading_stories,
            reading_history,
            reading_followups,
        )


@router.callback_query(F.data.startswith("stories:add:"))
async def add_reading_screen(
    callback: CallbackQuery,
    state: FSMContext,
    onboarding: OnboardingService,
    reading_stories: ReadingStoryService,
    reading_history: ReadingHistoryService,
) -> None:
    await callback.answer()
    if not isinstance(callback.message, Message):
        return
    parsed = _parse_story_page(callback.data, "stories:add:")
    user = await onboarding.current_user(callback.from_user.id)
    if parsed is None or user is None:
        await callback.message.answer(_STALE)
        return
    story_id, page = parsed
    try:
        story = await reading_stories.get(user.id, story_id)
    except ReadingStoryNotFoundError:
        await callback.message.answer(_STALE)
        return
    choices = await reading_history.list_ready_all(user.id, page=page, page_size=_PAGE_SIZE)
    buttons = _reading_buttons(choices.items, page=page, selecting=True)
    await state.clear()
    await state.update_data({_ADD_STORY_KEY: str(story.id)})
    await show_screen(
        callback.message,
        Scene.HISTORY,
        f"Добавить разбор в «{escape(story.title)}»\n\n"
        "Выберите готовый разбор. Если он уже связан с другой историей, связь будет "
        "перенесена сюда. Сам разбор не изменится. Время указано по Москве.",
        reply_markup=story_add_readings_keyboard(
            story.id,
            buttons,
            page=choices.page,
            has_next=choices.has_next,
        ),
        state=state,
    )


@router.callback_query(F.data.startswith(STORY_PICK_PREFIX))
@router.callback_query(F.data.startswith(STORY_UNLINK_PREFIX))
async def change_story_link(
    callback: CallbackQuery,
    state: FSMContext,
    onboarding: OnboardingService,
    reading_stories: ReadingStoryService,
    reading_history: ReadingHistoryService,
    reading_followups: ReadingFollowUpService,
) -> None:
    message = _private_message(callback)
    if message is None:
        await callback.answer()
        return
    user = await onboarding.current_user(callback.from_user.id)
    if user is None or user.privacy_status != "active":
        await callback.answer(_NOT_ONBOARDED, show_alert=True)
        return
    # Old buttons identified only a reading. Do not infer their intended folder
    # from the latest picker or from a membership that may have moved.
    pick = parse_story_pick(callback.data)
    target = pick or parse_story_unlink(callback.data)
    if target is None or (
        pick and _uuid_value((await state.get_data()).get(_ADD_STORY_KEY)) != pick[0]
    ):
        await callback.answer()
        await message.answer(
            "Кнопка устарела. Откройте нужную историю ещё раз.", reply_markup=back_to_readings()
        )
        return
    story_id, reading_id = target
    try:
        if pick:
            await reading_stories.link_reading(user.id, story_id, reading_id)
        elif not await reading_stories.unlink_reading(user.id, story_id, reading_id):
            await callback.answer()
            await message.answer("В этой истории разбора уже нет.", reply_markup=back_to_readings())
            return
    except (ReadingStoryNotFoundError, ReadingStoryReadingError):
        await callback.answer()
        await message.answer(_STALE, reply_markup=back_to_readings())
        return
    await callback.answer("Разбор добавлен" if pick else "Разбор убран из истории")
    await state.clear()
    await _show_story(
        message, user.id, story_id, 0, state, reading_stories, reading_history, reading_followups
    )


@router.callback_query(F.data.startswith("stories:delete:yes:"))
async def confirm_story_delete(
    callback: CallbackQuery,
    state: FSMContext,
    onboarding: OnboardingService,
    reading_stories: ReadingStoryService,
    reading_history: ReadingHistoryService,
    reading_followups: ReadingFollowUpService,
) -> None:
    if not isinstance(callback.message, Message):
        await callback.answer()
        return
    story_id = _parse_uuid(callback.data, "stories:delete:yes:")
    user = await onboarding.current_user(callback.from_user.id)
    if story_id is None or user is None:
        await callback.answer("История уже недоступна.", show_alert=True)
        return
    try:
        await reading_stories.delete(user.id, story_id)
    except ReadingStoryNotFoundError:
        await callback.answer("История уже удалена.")
    else:
        await callback.answer("История удалена")
    await _show_hub(
        callback.message,
        callback.from_user.id,
        state,
        onboarding,
        reading_stories,
        reading_history,
        reading_followups,
    )


@router.callback_query(F.data.startswith("stories:delete:"))
async def prompt_story_delete(
    callback: CallbackQuery,
    state: FSMContext,
    onboarding: OnboardingService,
    reading_stories: ReadingStoryService,
) -> None:
    await callback.answer()
    if not isinstance(callback.message, Message):
        return
    story_id = _parse_uuid(callback.data, "stories:delete:")
    user = await onboarding.current_user(callback.from_user.id)
    if story_id is None or user is None:
        await callback.message.answer(_STALE)
        return
    try:
        story = await reading_stories.get(user.id, story_id)
    except ReadingStoryNotFoundError:
        await callback.message.answer(_STALE)
        return
    await show_screen(
        callback.message,
        Scene.HISTORY,
        f"Удалить историю «{escape(story.title)}»?\n\n"
        "Удалится только эта история, её название и связи. Сами разборы останутся "
        "доступны в «Моих разборах».",
        reply_markup=story_delete_confirmation_keyboard(story.id),
        state=state,
    )


@router.callback_query(F.data.startswith("stories:unavailable:"))
async def unavailable_reading(callback: CallbackQuery) -> None:
    await callback.answer(
        "Этот старый тип разбора пока нельзя открыть из истории.", show_alert=True
    )


async def _show_hub(
    message: Message,
    telegram_user_id: int,
    state: FSMContext,
    onboarding: OnboardingService,
    reading_stories: ReadingStoryService,
    reading_history: ReadingHistoryService,
    reading_followups: ReadingFollowUpService,
    *,
    page: int = 0,
) -> None:
    await state.clear()
    user = await onboarding.current_user(telegram_user_id)
    if user is None or user.privacy_status != "active":
        await message.answer(_NOT_ONBOARDED)
        return
    choices = await reading_history.list_ready_all(user.id, page=page, page_size=_PAGE_SIZE)
    if page and not choices.items:
        # A saved page can disappear after deletion or retention cleanup.
        choices = await reading_history.list_ready_all(user.id, page=0, page_size=_PAGE_SIZE)
    buttons = await _annotated_buttons(user.id, choices.items, choices.page, reading_followups)
    has_stories = await reading_stories.has_stories(user.id)
    text = "📚 Мои разборы\n\n"
    text += _legend(buttons) if buttons else "Здесь появятся ваши готовые разборы."
    await show_screen(
        message,
        Scene.HISTORY if buttons or has_stories else Scene.HISTORY_EMPTY,
        text,
        reply_markup=stories_hub_keyboard(
            buttons, has_stories=has_stories, page=choices.page, has_next=choices.has_next
        ),
        state=state,
    )


def _legend(buttons: Sequence[StoryReadingButton]) -> str:
    lines = ["Сначала новые разборы. Время московское."]
    if any(button.active_followup for button in buttons):
        lines.append("🟢 Можно задать вопрос без доплаты.")
    if any(button.full and not button.active_followup for button in buttons):
        lines.append("🔓 Полный разбор можно открыть снова без списания.")
    return "\n".join(lines)


def _reading_buttons(
    items: Sequence[ReadingHistoryChoice], *, page: int, selecting: bool = False
) -> tuple[StoryReadingButton, ...]:
    buttons = [_reading_button(item, selecting=selecting) for item in items]
    # Two readings can finish in the same minute. Keep callbacks bound to IDs.
    counts = Counter(button.label for button in buttons)
    return tuple(
        replace(button, title=f"№{index} · {button.title}") if counts[button.label] > 1 else button
        for index, button in enumerate(buttons, start=page * _PAGE_SIZE + 1)
    )


async def _annotated_buttons(
    user_id: UUID,
    items: Sequence[ReadingHistoryChoice],
    page: int,
    reading_followups: ReadingFollowUpService,
) -> tuple[StoryReadingButton, ...]:
    buttons = []
    for button in _reading_buttons(items, page=page):
        if button.full:
            try:
                followup = await reading_followups.inspect(
                    reading_id=button.reading_id, user_id=user_id
                )
            except Exception:
                # A missing indicator must not hide any of the owner's paid readings.
                logger.warning("reading_history_session_check_failed")
                buttons.append(button)
                continue
            if _has_active_followup(followup.status, followup.remaining_questions):
                buttons.append(replace(button, active_followup=True))
                continue
        buttons.append(button)
    return tuple(buttons)


def _has_active_followup(status: ReadingFollowUpStatus, remaining_questions: int) -> bool:
    if remaining_questions <= 0:
        return False
    return status in {
        ReadingFollowUpStatus.READY,
        ReadingFollowUpStatus.COMPLETED,
        ReadingFollowUpStatus.CORRUPTED_HISTORY,
    }


async def _show_story(
    message: Message,
    user_id: UUID,
    story_id: UUID,
    page: int,
    state: FSMContext,
    reading_stories: ReadingStoryService,
    reading_history: ReadingHistoryService,
    reading_followups: ReadingFollowUpService,
) -> None:
    story = await reading_stories.get(user_id, story_id)
    metadata = await reading_history.ready_metadata(user_id, story.reading_ids)
    max_page = max((len(metadata) - 1) // _PAGE_SIZE, 0)
    visible_page = min(max(page, 0), max_page)
    start = visible_page * _PAGE_SIZE
    visible = metadata[start : start + _PAGE_SIZE]
    buttons = await _annotated_buttons(user_id, visible, visible_page, reading_followups)
    count = len(metadata)
    body = f"📖 <b>{escape(story.title)}</b>\n\n" + (
        f"Выберите разбор. ✕ убирает его только из этой истории.\n\n{_legend(buttons)}"
        if count
        else "Здесь пока нет разборов. Добавьте любой готовый разбор вручную."
    )
    await show_screen(
        message,
        Scene.HISTORY if count else Scene.HISTORY_EMPTY,
        body,
        reply_markup=story_detail_keyboard(
            story.id,
            buttons,
            page=visible_page,
            has_next=start + _PAGE_SIZE < count,
        ),
        state=state,
    )


def _reading_button(item: ReadingHistoryChoice, *, selecting: bool = False) -> StoryReadingButton:
    meta = _FLOW_META.get(item.persona_code)
    local = item.created_at.astimezone(_DISPLAY_ZONE)
    if meta is None:
        label = f"{local:%d.%m.%Y %H:%M} · Разбор"
        callback = f"stories:unavailable:{item.reading_id}"
    else:
        if item.persona_code == HOROSCOPE_FLOW.persona_code:
            # A forecast has a frozen target date, distinct from its creation time.
            label = f"{meta.emoji} {local:%H:%M} · {history_label(item.topic, local)}"
        else:
            topic = meta.topic_labels.get(item.topic, meta.fallback)
            label = f"{meta.emoji} {local:%d.%m.%Y %H:%M} · {topic}"
        callback = f"{meta.namespace}:history:open:{item.reading_id}"
    full = meta is not None and not selecting and item.status == "full_ready"
    return StoryReadingButton(item.reading_id, label, callback, full=full)


def _parse_uuid(data: str | None, prefix: str) -> UUID | None:
    raw = data or ""
    if not raw.startswith(prefix):
        return None
    try:
        return UUID(raw.removeprefix(prefix))
    except ValueError:
        return None


def _parse_story_page(data: str | None, prefix: str) -> tuple[UUID, int] | None:
    raw = data or ""
    if not raw.startswith(prefix):
        return None
    value = raw.removeprefix(prefix)
    story_raw, separator, page_raw = value.rpartition(":")
    if not separator:
        story_raw, page_raw = value, "0"
    if len(page_raw) > 7:
        return None
    try:
        story_id = UUID(story_raw)
        page = int(page_raw)
    except ValueError:
        return None
    return story_id, max(page, 0)


def _uuid_value(value: object) -> UUID | None:
    try:
        return UUID(str(value))
    except (TypeError, ValueError):
        return None
