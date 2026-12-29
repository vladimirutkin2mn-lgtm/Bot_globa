"""Transient story-continuation context and Telegram-safe direct-link callbacks."""

from base64 import urlsafe_b64decode, urlsafe_b64encode
from binascii import Error as Base64Error
from uuid import UUID

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from app.domain.reading_checkout_resume import (
    ReadingCheckoutTarget,
    parse_reading_resume_callback,
)

STORY_CONTINUATION_ID_KEY = "reading_story_continuation_id"
STORY_QUESTION_PREFIX = "stories:ask:"
STORY_PICK_PREFIX = "stories:pick:"
STORY_UNLINK_PREFIX = "stories:unlink:"
DIRECT_STORY_LINK_PREFIX = "stories:here:"
_GENERIC_STORY_LINK_PREFIX = "stories:link:"
_TARGET_BUTTON = "＋ Добавить в эту историю"


def continuation_story_id(data: dict[str, object]) -> UUID | None:
    value = data.get(STORY_CONTINUATION_ID_KEY)
    try:
        return UUID(value) if isinstance(value, str) else None
    except ValueError:
        return None


def direct_story_link_callback(story_id: UUID, reading_id: UUID) -> str:
    return _pair_callback(DIRECT_STORY_LINK_PREFIX, story_id, reading_id)


def story_question_callback(story_id: UUID, reading_id: UUID) -> str:
    """Keep retry and next question attached to the same reading even after a new link."""
    return _pair_callback(STORY_QUESTION_PREFIX, story_id, reading_id)


def story_pick_callback(story_id: UUID, reading_id: UUID) -> str:
    return _pair_callback(STORY_PICK_PREFIX, story_id, reading_id)


def story_unlink_callback(story_id: UUID, reading_id: UUID) -> str:
    return _pair_callback(STORY_UNLINK_PREFIX, story_id, reading_id)


def _pair_callback(prefix: str, story_id: UUID, reading_id: UUID) -> str:
    callback = f"{prefix}{_compact_uuid(story_id)}:{_compact_uuid(reading_id)}"
    if len(callback.encode("utf-8")) > 64:
        raise ValueError("story callback exceeds Telegram callback-data limit")
    return callback


def parse_direct_story_link(data: str | None) -> tuple[UUID, UUID] | None:
    return _parse_pair(data, DIRECT_STORY_LINK_PREFIX)


def parse_story_question(data: str | None) -> tuple[UUID, UUID] | None:
    return _parse_pair(data, STORY_QUESTION_PREFIX)


def parse_story_pick(data: str | None) -> tuple[UUID, UUID] | None:
    return _parse_pair(data, STORY_PICK_PREFIX)


def parse_story_unlink(data: str | None) -> tuple[UUID, UUID] | None:
    return _parse_pair(data, STORY_UNLINK_PREFIX)


def _parse_pair(data: str | None, prefix: str) -> tuple[UUID, UUID] | None:
    raw = data or ""
    if not raw.startswith(prefix):
        return None
    payload = raw.removeprefix(prefix)
    parts = payload.split(":")
    if len(parts) != 2:
        return None
    story_id = _expand_uuid(parts[0])
    reading_id = _expand_uuid(parts[1])
    if story_id is None or reading_id is None:
        return None
    return story_id, reading_id


def target_story_keyboard(
    markup: InlineKeyboardMarkup,
    story_id: UUID | None,
    reading_id: UUID,
) -> InlineKeyboardMarkup:
    """Target story-save and checkout-resume actions at the selected story."""

    if story_id is None:
        return markup
    generic = f"{_GENERIC_STORY_LINK_PREFIX}{reading_id}"
    targeted = direct_story_link_callback(story_id, reading_id)
    rows: list[list[InlineKeyboardButton]] = []
    for row in markup.inline_keyboard:
        replaced: list[InlineKeyboardButton] = []
        for button in row:
            callback_data = button.callback_data
            if callback_data == generic:
                replaced.append(InlineKeyboardButton(text=_TARGET_BUTTON, callback_data=targeted))
                continue
            quote = ":offer:" in (callback_data or "")
            checkout_target = parse_reading_resume_callback(
                (callback_data or "").replace(":offer:", ":unlock:", 1)
            )
            if (
                checkout_target is not None
                and checkout_target.reading_id == reading_id
                and checkout_target.story_id is None
            ):
                target = ReadingCheckoutTarget(reading_id, checkout_target.persona_code, story_id)
                data = target.offer_callback if quote else target.callback_data
                replaced.append(button.model_copy(update={"callback_data": data}))
                continue
            replaced.append(button)
        rows.append(replaced)
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _compact_uuid(value: UUID) -> str:
    return urlsafe_b64encode(value.bytes).decode("ascii").rstrip("=")


def _expand_uuid(value: str) -> UUID | None:
    if len(value) != 22:
        return None
    try:
        raw = urlsafe_b64decode(f"{value}==".encode("ascii"))
        return UUID(bytes=raw) if len(raw) == 16 else None
    except (Base64Error, UnicodeEncodeError, ValueError):
        return None
