"""Telegram keyboards for user-managed reading stories."""

from collections.abc import Sequence
from dataclasses import dataclass
from uuid import UUID

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from app.bot.reading_story_context import (
    story_pick_callback,
    story_question_callback,
    story_unlink_callback,
)
from app.domain.reading_story import ReadingStoryView


@dataclass(frozen=True, slots=True)
class StoryReadingButton:
    reading_id: UUID
    title: str
    open_callback: str
    active_followup: bool = False
    full: bool = False

    @property
    def label(self) -> str:
        if self.active_followup:
            return f"🟢 {self.title}"
        return f"🔓 {self.title}" if self.full else self.title

    def open_button(self) -> InlineKeyboardButton:
        return InlineKeyboardButton(text=self.label, callback_data=self.open_callback)


def _compact_title(title: str, limit: int = 46) -> str:
    return title if len(title) <= limit else f"{title[: limit - 1].rstrip()}…"


def _pagination(prefix: str, page: int, has_next: bool) -> list[InlineKeyboardButton]:
    navigation = []
    if page > 0:
        navigation.append(InlineKeyboardButton(text="← Новее", callback_data=f"{prefix}{page - 1}"))
    if has_next:
        navigation.append(
            InlineKeyboardButton(text="Раньше →", callback_data=f"{prefix}{page + 1}")
        )
    return navigation


def stories_hub_keyboard(
    readings: Sequence[StoryReadingButton],
    *,
    has_stories: bool,
    page: int,
    has_next: bool,
) -> InlineKeyboardMarkup:
    rows = [[reading.open_button()] for reading in readings]
    if navigation := _pagination("stories:page:", page, has_next):
        rows.append(navigation)
    filters = [InlineKeyboardButton(text="По практикам", callback_data="stories:all")]
    if has_stories:
        filters.append(
            InlineKeyboardButton(text="📖 Мои истории", callback_data="stories:folders:0")
        )
    if readings or has_stories:
        rows.append(filters)
    rows.append([InlineKeyboardButton(text="← В меню", callback_data="menu:home")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def story_folders_keyboard(
    stories: Sequence[ReadingStoryView],
    *,
    page: int,
    has_next: bool,
) -> InlineKeyboardMarkup:
    rows = [
        [
            InlineKeyboardButton(
                text=f"📖 {_compact_title(story.title)}",
                callback_data=f"stories:open:{story.id}:0",
            )
        ]
        for story in stories
    ]
    if navigation := _pagination("stories:folders:", page, has_next):
        rows.append(navigation)
    rows.extend(
        [
            [InlineKeyboardButton(text="＋ Новая история", callback_data="stories:create")],
            [InlineKeyboardButton(text="← К моим разборам", callback_data="menu:readings")],
        ]
    )
    return InlineKeyboardMarkup(inline_keyboard=rows)


def story_all_readings_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="🔮 Таролог", callback_data="tarot:history")],
            [InlineKeyboardButton(text="💞 Любовный оракул", callback_data="love:history")],
            [InlineKeyboardButton(text="🌙 Внутренний разбор", callback_data="psy:history")],
            [InlineKeyboardButton(text="🪐 Астролог", callback_data="astro:history")],
            [InlineKeyboardButton(text="← К моим разборам", callback_data="menu:readings")],
        ]
    )


def story_title_cancel_keyboard(story_id: UUID | None = None) -> InlineKeyboardMarkup:
    callback = "stories:folders:0" if story_id is None else f"stories:open:{story_id}:0"
    label = "← К историям" if story_id is None else "← Назад к истории"
    return InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text=label, callback_data=callback)]]
    )


def story_detail_keyboard(
    story_id: UUID,
    readings: Sequence[StoryReadingButton],
    *,
    page: int,
    has_next: bool,
) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    if len(readings) == 1 and readings[0].full and page == 0 and not has_next:
        rows.append(
            [
                InlineKeyboardButton(
                    text="✨ Продолжить историю",
                    callback_data=story_question_callback(story_id, readings[0].reading_id),
                )
            ]
        )
    for reading in readings:
        rows.append(
            [
                reading.open_button(),
                InlineKeyboardButton(
                    text="✕",
                    callback_data=story_unlink_callback(story_id, reading.reading_id),
                ),
            ]
        )
    navigation: list[InlineKeyboardButton] = []
    if page > 0:
        navigation.append(
            InlineKeyboardButton(
                text="← Назад",
                callback_data=f"stories:open:{story_id}:{page - 1}",
            )
        )
    if has_next:
        navigation.append(
            InlineKeyboardButton(
                text="Вперёд →",
                callback_data=f"stories:open:{story_id}:{page + 1}",
            )
        )
    if navigation:
        rows.append(navigation)
    rows.extend(
        [
            [
                InlineKeyboardButton(
                    text="＋ Добавить разбор",
                    callback_data=f"stories:add:{story_id}:0",
                )
            ],
            [
                InlineKeyboardButton(
                    text="✏️ Переименовать",
                    callback_data=f"stories:rename:{story_id}",
                ),
                InlineKeyboardButton(
                    text="🗑 Удалить",
                    callback_data=f"stories:delete:{story_id}",
                ),
            ],
            [InlineKeyboardButton(text="← К историям", callback_data="stories:folders:0")],
        ]
    )
    return InlineKeyboardMarkup(inline_keyboard=rows)


def story_add_readings_keyboard(
    story_id: UUID,
    readings: Sequence[StoryReadingButton],
    *,
    page: int,
    has_next: bool,
) -> InlineKeyboardMarkup:
    rows = [
        [
            InlineKeyboardButton(
                text=reading.label,
                callback_data=story_pick_callback(story_id, reading.reading_id),
            )
        ]
        for reading in readings
    ]
    navigation: list[InlineKeyboardButton] = []
    if page > 0:
        navigation.append(
            InlineKeyboardButton(
                text="← Назад",
                callback_data=f"stories:add:{story_id}:{page - 1}",
            )
        )
    if has_next:
        navigation.append(
            InlineKeyboardButton(
                text="Вперёд →",
                callback_data=f"stories:add:{story_id}:{page + 1}",
            )
        )
    if navigation:
        rows.append(navigation)
    rows.append(
        [
            InlineKeyboardButton(
                text="← Назад к истории",
                callback_data=f"stories:open:{story_id}:0",
            )
        ]
    )
    return InlineKeyboardMarkup(inline_keyboard=rows)


def story_delete_confirmation_keyboard(story_id: UUID) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="Да, удалить историю",
                    callback_data=f"stories:delete:yes:{story_id}",
                )
            ],
            [
                InlineKeyboardButton(
                    text="← Отмена",
                    callback_data=f"stories:open:{story_id}:0",
                )
            ],
        ]
    )


def story_continuation_cancel_keyboard(story_id: UUID) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="← Назад к истории",
                    callback_data=f"stories:open:{story_id}:0",
                )
            ]
        ]
    )
