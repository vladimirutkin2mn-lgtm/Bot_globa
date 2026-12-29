"""Leave a paid question before commands and navigation are routed elsewhere."""

from collections.abc import Awaitable, Callable
from typing import Any

from aiogram import BaseMiddleware
from aiogram.types import CallbackQuery, Message, TelegramObject

from app.bot.reading_followup_handlers import CONTEXT_PREFIX, REPLAY_PREFIX
from app.bot.states import ReadingFollowUpStates


class FollowUpNavigationMiddleware(BaseMiddleware):
    async def __call__(
        self,
        handler: Callable[[TelegramObject, dict[str, Any]], Awaitable[Any]],
        event: TelegramObject,
        data: dict[str, Any],
    ) -> Any:
        if data.get("raw_state") == ReadingFollowUpStates.waiting_for_question.state:
            command = isinstance(event, Message) and (event.text or "").lstrip().startswith("/")
            # The two in-place actions validate the question screen themselves.
            leaving = isinstance(event, CallbackQuery) and not (event.data or "").startswith(
                (CONTEXT_PREFIX, REPLAY_PREFIX)
            )
            if command or leaving:
                await data["state"].clear()
                data["raw_state"] = None
        return await handler(event, data)
