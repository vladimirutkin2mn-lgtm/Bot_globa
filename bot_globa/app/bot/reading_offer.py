"""Separate checking the price of a reading from authorizing one session."""

from uuid import UUID

from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from app.domain.reading_checkout_resume import ReadingCheckoutTarget, parse_reading_resume_callback
from app.services.reading_offer import ReadingAction

SESSION_TERMS = (
    "Сеанс включает до 3 уточняющих вопросов в течение 24 часов с первого открытия полного разбора."
)
USE_SESSION = "Открыть за 1 сеанс"
AFTER_PAYMENT = "После оплаты · открыть за 1 сеанс"


def preview_action(
    reading_id: UUID, persona_code: str, price: str | int, action: ReadingAction
) -> InlineKeyboardButton:
    target = ReadingCheckoutTarget(reading_id, persona_code)
    if action is ReadingAction.USE_SESSION:
        return InlineKeyboardButton(text=USE_SESSION, callback_data=target.callback_data)
    if action is ReadingAction.BUY:
        label = f"Купить сеанс — {price}"
    elif action is ReadingAction.REOPEN:
        label = "Открыть снова без списания"
    else:
        label = "Проверить доступ к разбору"
    return InlineKeyboardButton(text=label, callback_data=target.offer_callback)


def offer_target(callback: CallbackQuery) -> ReadingCheckoutTarget | None:
    value = callback.data or ""
    if ":offer:" in value:
        return parse_reading_resume_callback(value.replace(":offer:", ":unlock:", 1))
    # Buttons sent before this change used the same callback for a price and a
    # spend. Recheck those old quotes even when a session has since been credited.
    target = parse_reading_resume_callback(value)
    if target is None or not isinstance(callback.message, Message):
        return None
    markup = callback.message.reply_markup
    if not markup or not any(
        b.callback_data == value and b.text in (USE_SESSION, AFTER_PAYMENT)
        for row in markup.inline_keyboard
        for b in row
    ):
        return target
    return None


def confirm_session_keyboard(target: ReadingCheckoutTarget) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text=USE_SESSION, callback_data=target.callback_data)],
            [InlineKeyboardButton(text="← Мои разборы", callback_data="menu:readings")],
        ]
    )


def history_title(title: str, status: str) -> str:
    return f"Открыть снова · {title}" if status == "full_ready" else title
