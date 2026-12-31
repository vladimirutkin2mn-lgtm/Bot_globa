"""Collapse a burst of unlock taps only after the last Telegram part was accepted."""

import logging
from collections.abc import Awaitable, Callable
from dataclasses import replace
from hashlib import sha256
from time import time
from typing import Any
from uuid import UUID

from aiogram import BaseMiddleware
from aiogram.enums import ChatType
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, Message, TelegramObject

from app.domain.reading_checkout_resume import parse_reading_resume_callback

logger = logging.getLogger(__name__)
_WINDOW_SECONDS = 4
_MAX_RECENT = 8


def _key(reading_id: UUID) -> str:
    return sha256(reading_id.bytes).hexdigest()


def _receipts(state: FSMContext) -> FSMContext:
    # One encrypted record per chat. Account deletion clears all FSM destinies.
    return FSMContext(storage=state.storage, key=replace(state.key, destiny="recent_unlocks"))


async def _recent(receipts: FSMContext, *, prune: bool = False) -> dict[str, float]:
    now = time()
    stored = await receipts.get_data()
    active = {
        key: timestamp
        for key, timestamp in stored.items()
        if isinstance(timestamp, int | float) and 0 <= now - timestamp < _WINDOW_SECONDS
    }
    if prune and len(active) != len(stored):
        await receipts.set_data(active)
    return active


async def mark_full_delivered(state: FSMContext, reading_id: UUID) -> None:
    """Never turn a successful delivery into a failed update if storage is unavailable."""
    try:
        receipts = _receipts(state)
        recent = await _recent(receipts)
        recent[_key(reading_id)] = time()
        newest = sorted(recent.items(), key=lambda item: item[1])[-_MAX_RECENT:]
        await receipts.set_data(dict(newest))
    except Exception:
        logger.warning("reading_unlock_receipt_write_failed")


class ReadingUnlockGuard(BaseMiddleware):
    """PostgresEventIsolation already serializes this check and delivery across workers."""

    async def __call__(
        self,
        handler: Callable[[TelegramObject, dict[str, Any]], Awaitable[Any]],
        event: TelegramObject,
        data: dict[str, Any],
    ) -> Any:
        if (
            isinstance(event, CallbackQuery)
            and isinstance(event.message, Message)
            and event.message.chat.type == ChatType.PRIVATE
            and event.message.chat.id == event.from_user.id
            and (
                target := parse_reading_resume_callback(
                    (event.data or "").replace(":offer:", ":unlock:", 1)
                )
            )
            is not None
        ):
            try:
                recent = await _recent(_receipts(data["state"]), prune=True)
            except Exception:
                # A missing receipt must not block access to a paid reading.
                logger.warning("reading_unlock_receipt_read_failed")
            else:
                if _key(target.reading_id) in recent:
                    data["duplicate_unlock"] = True
                    await event.answer("Разбор уже отправлен в этот чат.")
                    return None
        return await handler(event, data)
