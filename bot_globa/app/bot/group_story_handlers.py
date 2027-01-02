"""Group-only commands, buttons and recoverable edits for past lives and the deck."""

import asyncio
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
from secrets import compare_digest
from time import monotonic

from aiogram import Bot, F
from aiogram.enums import ChatType
from aiogram.exceptions import (
    TelegramAPIError,
    TelegramBadRequest,
    TelegramForbiddenError,
    TelegramRetryAfter,
)
from aiogram.filters import Command, CommandObject
from aiogram.types import CallbackQuery, Message

from app.bot.group_handlers import router
from app.bot.group_story_views import Screen, card_screen, deck_screen, feedback, story_screen
from app.services.group_story import Board, GroupStoryService, RoomKey

logger = logging.getLogger(__name__)
_GROUPS = {ChatType.GROUP, ChatType.SUPERGROUP}


def _key(message: Message) -> RoomKey | None:
    if message.chat.type not in _GROUPS:
        return None
    if message.is_topic_message and not message.message_thread_id:
        return None
    return RoomKey(
        message.chat.id, (message.message_thread_id or 0) if message.is_topic_message else 0
    )


async def _send(bot: Bot, key: RoomKey, screen: Screen) -> int:
    sent = await bot.send_message(
        key.chat_id,
        screen.text,
        message_thread_id=key.topic_id or None,
        reply_markup=screen.keyboard,
        request_timeout=5,
    )
    return sent.message_id


async def _start(
    bot: Bot,
    service: GroupStoryService,
    key: RoomKey,
    *,
    previous: tuple[int, str] | None = None,
    boost: str = "",
) -> str:
    async def publish(board: Board) -> int:
        return await _send(bot, key, story_screen(board))

    return await service.start(key, publish, previous=previous, boost=boost)


@router.message(F.chat.type.in_(_GROUPS), Command("pastlife", "deck"))
async def story_command(
    message: Message, command: CommandObject, bot: Bot, group_stories: GroupStoryService
) -> None:
    key = _key(message)
    if not key or message.sender_chat or not message.from_user or message.from_user.is_bot:
        return
    if command.command == "deck":
        await _send(bot, key, deck_screen(await group_stories.deck(key), bool(key.topic_id)))
    else:
        result = await _start(bot, group_stories, key)
        if result != "started":
            await bot.send_message(
                key.chat_id, feedback(result), message_thread_id=key.topic_id or None
            )


async def _edit(bot: Bot, key: RoomKey, message_id: int, screen: Screen) -> None:
    try:
        await bot.edit_message_text(
            screen.text,
            chat_id=key.chat_id,
            message_id=message_id,
            reply_markup=screen.keyboard,
            request_timeout=5,
        )
    except TelegramBadRequest as error:
        if "message is not modified" not in error.message.lower():
            raise


async def _navigate(
    bot: Bot,
    service: GroupStoryService,
    key: RoomKey,
    message_id: int,
    actor: int,
    parts: list[str],
) -> str:
    match parts:
        case ["start"]:
            return await _start(bot, service, key)
        case ["again", token]:
            return await _start(bot, service, key, previous=(message_id, token))
        case ["use", handle]:
            return await _start(bot, service, key, boost=handle)
        case ["deck"]:
            await _send(bot, key, deck_screen(await service.deck(key), bool(key.topic_id)))
            return ""
        case ["page", page] if page in ("0", "1", "2", "3", "4"):
            screen = deck_screen(await service.deck(key), bool(key.topic_id), int(page))
        case ["card", handle] | ["remove", handle] | ["confirm", handle, _]:
            deck = await service.deck(key)
            if handle not in deck:
                return "stale"
            if parts[0] == "card":
                screen = card_screen(handle, deck[handle])
            else:
                proof = service.confirmation(key, message_id, handle, actor)
                if parts[0] == "confirm" and not compare_digest(parts[2], proof):
                    return "admin"
                admins = await bot.get_chat_administrators(key.chat_id, request_timeout=5)
                if not any(admin.user.id == actor for admin in admins):
                    return "admin"
                if parts[0] == "remove":
                    screen = card_screen(handle, deck[handle], proof)
                else:
                    if not await service.remove(key, handle):
                        return "stale"
                    screen = deck_screen(await service.deck(key), bool(key.topic_id))
        case [action, token] if action in ("0", "1", "2", "mine", "leave", "yes", "no"):
            return await service.act(key, message_id, token, actor, action)
        case _:
            return "stale"
    await _edit(bot, key, message_id, screen)
    return ""


async def _ack(bot: Bot, callback: CallbackQuery, result: str) -> None:
    # Failure to dismiss the toast must not replay an already-applied group action.
    with suppress(TelegramAPIError, TimeoutError):
        await bot.answer_callback_query(
            callback.id, text=feedback(result) if result else None, request_timeout=3
        )


@router.callback_query(F.data.startswith("gl:"))
async def story_button(callback: CallbackQuery, bot: Bot, group_stories: GroupStoryService) -> None:
    message, data = callback.message, callback.data
    if (
        not isinstance(message, Message)
        or not (key := _key(message))
        or callback.from_user.is_bot
        or not message.from_user
        or message.from_user.id != bot.id
        or not data
        or not data.isascii()
        or not message.reply_markup
        or not any(
            button.callback_data == data
            for row in message.reply_markup.inline_keyboard
            for button in row
        )
    ):
        await _ack(bot, callback, "stale")
        return
    try:
        result = await _navigate(
            bot,
            group_stories,
            key,
            message.message_id,
            callback.from_user.id,
            data.split(":")[1:],
        )
    except (TelegramAPIError, TimeoutError):
        result = "retry"
    # Private feedback stays inside the callback toast. Never DM the player.
    await _ack(bot, callback, result)


async def flush_stories(bot: Bot, service: GroupStoryService) -> None:
    async def deliver(board: Board) -> int:
        try:
            await _edit(bot, board.key, board.message_id, story_screen(board))
        except TelegramRetryAfter as exc:
            return max(1, exc.retry_after)
        except (TelegramBadRequest, TelegramForbiddenError):
            return -1
        except (TelegramAPIError, TimeoutError):
            return 2
        return 0

    await service.advance()
    stop_at = monotonic() + 2
    for _ in range(20):
        if monotonic() >= stop_at or not await service.deliver_one(deliver):
            break


@asynccontextmanager
async def story_timer(bot: Bot, service: GroupStoryService) -> AsyncIterator[None]:
    """Both polling and the durable feed_update worker need the same timer."""

    async def run() -> None:
        while True:
            try:
                await flush_stories(bot, service)
            except Exception:
                logger.warning("group_story_tick_failed")
            await asyncio.sleep(1)

    task = asyncio.create_task(run())
    try:
        yield
    finally:
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task
