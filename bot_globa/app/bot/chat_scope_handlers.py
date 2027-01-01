"""Keep personal Numa flows out of Telegram group chats.

This router must be registered before personal routers. Group games use their own
callbacks and remain untouched; old personal buttons in a group are redirected to a
private chat without collecting personal data there.
"""

from collections.abc import Awaitable, Callable
from typing import Any

from aiogram import BaseMiddleware, Bot, F, Router
from aiogram.enums import ChatType
from aiogram.filters import BaseFilter, Command, CommandStart
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
    TelegramObject,
)

from app.bot import group_handlers
from app.bot.daily_entry_handlers import router as daily_entry_router
from app.bot.daily_personal_topic_handlers import router as daily_personal_topic_router
from app.bot.public_share_handlers import insight_entry_router
from app.bot.reading_story_checkout_handlers import router as reading_story_checkout_router
from app.bot.work_phrase import router as work_phrase_router

router = Router(name="chat_scope")
_GROUP_CHAT = F.chat.type.in_({ChatType.GROUP, ChatType.SUPERGROUP})
_GROUP_TYPES = {ChatType.GROUP, ChatType.SUPERGROUP}

GROUP_ENTRY_TEXT = (
    "✨ <b>Numa в группе</b>\n\n"
    "Начните с 💞 /compatibility или ⚔️ /duel. Натальная карта не обязательна: "
    "если её нет, каждый участник сам выберет свой знак.\n\n"
    "Numa работает через команды и кнопки — читать обычную переписку для игр не нужно."
)

_PERSONAL_COMMANDS = (
    "tarot",
    "love",
    "psy",
    "astro",
    "settings",
    "birthprofile",
    "forgetme",
    "privacy",
    "subscribe",
    "unsub",
    "memory",
    "refund",
    "refund_status",
    "pay",
    "paysupport",
    "terms",
    "readings",
    "history",
)
_PERSONAL_CALLBACK_PREFIXES = (
    "privacy:",
    "report:",
    "rfu:",
    "rfb:",
    "rfs:",
    "menu:",
    "oracle:",
    "onboarding:",
    "tarot:",
    "love:",
    "psy:",
    "astro:",
    "memory:",
    "birth:",
    "profile:",
    "settings:",
    "credits:",
    "checkout:",
    "payment:",
    "subscription:",
    "refund:",
    "reading:",
    "readings:",
    "followup:",
    "history:",
    "story:",
    "stories:",
    "daily:",
    "horoscope:",
)
_PRACTICE_PAYLOADS = {"tarot", "love", "psy", "astro"}


class PrivateChatOwner(BaseMiddleware):
    """Reject an inconsistent private destination before drafts or replies are touched."""

    async def __call__(
        self,
        handler: Callable[[TelegramObject, dict[str, Any]], Awaitable[Any]],
        event: TelegramObject,
        data: dict[str, Any],
    ) -> Any:
        if isinstance(event, (Message, CallbackQuery)):
            message = event.message if isinstance(event, CallbackQuery) else event
            # Service receipts still need settlement, even when no reply may be sent.
            receipt = isinstance(event, Message) and event.successful_payment is not None
            if (
                message is not None
                and message.chat.type == ChatType.PRIVATE
                and not receipt
                and (event.from_user is None or message.chat.id != event.from_user.id)
            ):
                return None
        return await handler(event, data)


def restrict_personal_routes(dispatcher: Router, stars: Router) -> None:
    """Apply after registration. Redirect lists are UX, never the privacy boundary.

    Only the group games and redirect router are public. The redirect router's
    children are private. Do not filter inline queries,
    pre-checkout or subscription updates, which have their own authorization rules.
    """
    private = F.chat.type == ChatType.PRIVATE
    for child in dispatcher.chain_tail:
        if child in (dispatcher, router, group_handlers.router):
            continue
        # A payment receipt is a service event. Settle it even outside a private
        # chat, but never render a purchase screen there.
        child.message.filter((private | F.successful_payment) if child is stars else private)
        child.callback_query.filter(_private_callback)


async def _private_callback(callback: CallbackQuery) -> bool:
    message = callback.message
    return isinstance(message, Message) and message.chat.type == ChatType.PRIVATE


def is_personal_callback_data(data: str | None) -> bool:
    """Return true only for callbacks that belong to private product surfaces."""

    return bool(data and data.startswith(_PERSONAL_CALLBACK_PREFIXES))


def private_payload_for_command(text: str | None) -> str | None:
    """Preserve an explicit practice when redirecting a command to private chat."""

    if not text:
        return None
    command = text.split(maxsplit=1)[0].lstrip("/").split("@", maxsplit=1)[0].lower()
    return command if command in _PRACTICE_PAYLOADS else None


def private_payload_for_callback(data: str | None) -> str | None:
    """Preserve an explicit practice when an old group button is pressed."""

    if not data:
        return None
    prefix = data.split(":", maxsplit=1)[0]
    if prefix in _PRACTICE_PAYLOADS:
        return prefix
    if data.startswith("menu:"):
        target = data.split(":", maxsplit=1)[1]
        if target in _PRACTICE_PAYLOADS:
            return target
    return None


async def _private_keyboard(bot: Bot, payload: str | None) -> InlineKeyboardMarkup | None:
    me = await bot.get_me()
    if not me.username:
        return None
    username = me.username.removeprefix("@")
    url = f"https://t.me/{username}"
    if payload is not None:
        url = f"{url}?start={payload}"
    return InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text="Открыть Numa в личке", url=url)]]
    )


class GroupPersonalCallbackFilter(BaseFilter):
    """Match private callbacks only when they are pressed from a group message."""

    async def __call__(self, callback: CallbackQuery) -> bool:
        message = callback.message
        return (
            isinstance(message, Message)
            and message.chat.type in _GROUP_TYPES
            and is_personal_callback_data(callback.data)
        )


@router.message(CommandStart(), _GROUP_CHAT)
async def group_start(message: Message) -> None:
    """Treat every group /start payload as group entry, including startgroup=party."""

    await message.answer(GROUP_ENTRY_TEXT, reply_markup=group_handlers._party_menu_keyboard())


@router.message(Command(*_PERSONAL_COMMANDS), _GROUP_CHAT)
async def personal_command_in_group(message: Message, bot: Bot) -> None:
    """Never begin a personal command flow in a group chat."""

    await message.answer(
        "Продолжить можно в личном чате с Numa.",
        reply_markup=await _private_keyboard(bot, private_payload_for_command(message.text)),
    )


@router.callback_query(GroupPersonalCallbackFilter())
async def personal_callback_in_group(callback: CallbackQuery, bot: Bot) -> None:
    """Redirect legacy personal buttons without invoking their private handlers."""

    await callback.answer("Личный сценарий откроется в личном чате с Numa.")
    if not isinstance(callback.message, Message):
        return
    await callback.message.answer(
        "Этот сценарий личный. Продолжить его можно один на один с Numa.",
        reply_markup=await _private_keyboard(bot, private_payload_for_callback(callback.data)),
    )


# Child routers stay behind the group redirect but ahead of the generic personal routers.
# This keeps private callbacks private while allowing narrow entry points to override
# historical handlers without duplicating the dispatcher wiring.
router.include_router(daily_entry_router)
router.include_router(daily_personal_topic_router)
router.include_router(reading_story_checkout_router)
router.include_router(insight_entry_router)
router.include_router(work_phrase_router)
