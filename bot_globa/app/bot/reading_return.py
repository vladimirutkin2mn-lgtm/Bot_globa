"""A result is a navigation surface, not permission to submit another question."""

import logging
from uuid import UUID

from aiogram.enums import ChatType
from aiogram.filters import BaseFilter
from aiogram.fsm.context import FSMContext
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, Message

from app.bot.home_question import accepts_question
from app.bot.persona_flow import FOLLOWUP_NAMESPACE, MENU_BUTTON
from app.bot.reading_continuation_input import (
    SMALL_TALK,
    WITHOUT_CONTEXT,
    answer_continuation_hint,
    asks_remaining,
    continuation_hint,
)
from app.bot.scene_media import Scene
from app.bot.screen import show_screen
from app.services.onboarding import OnboardingService, OnboardingStep
from app.services.reading_history import ReadingHistoryService

logger = logging.getLogger(__name__)

DISPLAYED_READING = "displayed_reading"
RESTORED_PREVIEW = "restored_preview_input"


async def mark_reading_displayed(state: FSMContext, reading_id: UUID) -> None:
    """Called after the last part, including history replay. Never replace an active form."""
    try:
        if await state.get_state() is None:
            data = await state.get_data()
            if not data or data.keys() == {DISPLAYED_READING}:
                await state.set_data({DISPLAYED_READING: str(reading_id)})
    except Exception:
        # Failing this optional hint cannot make the inbox redeliver an accepted answer.
        logger.warning("reading_return_marker_failed")


class ReadingReturnFilter(BaseFilter):
    async def __call__(self, message: Message, state: FSMContext) -> bool | dict[str, UUID]:
        if (
            not message.text
            or message.text.lstrip().startswith("/")
            or message.forward_origin
            or message.chat.type != ChatType.PRIVATE
            or message.from_user is None
            or message.chat.id != message.from_user.id
        ):
            return False
        data = await state.get_data()
        value = data.get(DISPLAYED_READING)
        if data.keys() != {DISPLAYED_READING} or not isinstance(value, str):
            return False
        try:
            return {"displayed_reading": UUID(value)}
        except ValueError:
            return False


async def offer_reading_return(
    message: Message,
    state: FSMContext,
    displayed_reading: UUID,
    onboarding: OnboardingService,
    reading_history: ReadingHistoryService,
) -> None:
    if not message.text or message.from_user is None:
        return
    hint = continuation_hint(message.text, message)
    if hint and hint != WITHOUT_CONTEXT:
        if hint != SMALL_TALK:
            await answer_continuation_hint(message, state, hint)
        return
    if not hint and not (accepts_question(message, home=False) or asks_remaining(message.text)):
        await message.answer(
            "Откройте /start для настроек и управления данными. По оплате — /paysupport."
        )
        return
    user = await onboarding.current_user(message.from_user.id)
    if (
        user is None
        or user.privacy_status != "active"
        or OnboardingService.step_for(user) is not OnboardingStep.COMPLETE
    ):
        await state.clear()
        await message.answer("Чтобы продолжить, откройте /start.")
        return

    rows = [
        [InlineKeyboardButton(text="📚 Мои разборы", callback_data="menu:readings")],
        [InlineKeyboardButton(text="✨ Новый разбор", callback_data="oracle:auto")],
        [InlineKeyboardButton(text=MENU_BUTTON, callback_data="menu:home")],
    ]
    # An explicit reply can refer to an older message. Don't guess which reading it meant.
    if (
        not message.reply_to_message
        and not message.quote
        and not message.external_reply
        and not hint
        and await reading_history.owns_full(user.id, displayed_reading)
    ):
        rows.insert(
            0,
            [
                InlineKeyboardButton(
                    text="💬 Вернуться к этому разбору",
                    callback_data=f"{FOLLOWUP_NAMESPACE}:ask:{displayed_reading}",
                )
            ],
        )
    await show_screen(
        message,
        Scene.QUESTION,
        "Хотите вернуться к разбору или задать новый вопрос?\n\n"
        "Пока ничего не списано. Когда попрошу, отправьте вопрос ещё раз.",
        state=state,
        reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
    )
