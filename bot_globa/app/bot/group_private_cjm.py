"""Task 06: preserve the originating group game when moving to private chat."""

# ruff: noqa: PLW0603

from collections.abc import Callable

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from app.bot import group_cjm_v3, work_phrase
from app.domain.synastry import CompatibilityContext

_INSTALL_MARKERS: set[str] = set()
_PREVIOUS_PRECISION_KEYBOARD: Callable[..., InlineKeyboardMarkup] | None = None


def _precision_keyboard_with_private(
    username: str | None,
    *,
    context: CompatibilityContext,
    first_id: int,
    second_id: int,
    first_name: str,
    second_name: str,
) -> InlineKeyboardMarkup:
    """Keep pair-specific controls in the group and use only public entry codes in links."""

    assert _PREVIOUS_PRECISION_KEYBOARD is not None
    work_username = username if context is CompatibilityContext.WORK else None
    current = _PREVIOUS_PRECISION_KEYBOARD(
        None if work_username else username,
        context=context,
        first_id=first_id,
        second_id=second_id,
        first_name=first_name,
        second_name=second_name,
    )
    if work_username:
        base = f"https://t.me/{work_username.removeprefix('@')}?start="
        return InlineKeyboardMarkup(
            inline_keyboard=[
                [InlineKeyboardButton(text="Подготовить фразу", url=base + work_phrase.PAYLOAD)],
                [
                    InlineKeyboardButton(
                        text="🪐 Создать карту", url=base + "game_compatibility_astro"
                    )
                ],
                *current.inline_keyboard,
            ]
        )
    target = "love" if context is CompatibilityContext.LOVE else "astro"
    label = "💞 Разобрать отношения лично" if target == "love" else "🪐 Создать карту и вернуться"
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text=label,
                    callback_data=f"p108:private:compatibility:{target}",
                )
            ],
            *[list(row) for row in current.inline_keyboard],
        ]
    )


def install_group_private_cjm() -> None:
    """Patch the quick compatibility footer once after the Task 06 renderer is installed."""

    global _PREVIOUS_PRECISION_KEYBOARD

    if "group_private_cjm" in _INSTALL_MARKERS:
        return
    _PREVIOUS_PRECISION_KEYBOARD = group_cjm_v3._precision_keyboard
    group_cjm_v3._precision_keyboard = _precision_keyboard_with_private
    _INSTALL_MARKERS.add("group_private_cjm")
