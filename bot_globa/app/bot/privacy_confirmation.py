"""Short-lived, single-use deletion intent for one private account."""

from collections.abc import Awaitable, Callable
from time import time
from typing import Any
from uuid import UUID, uuid4

from aiogram import BaseMiddleware
from aiogram.enums import ChatType
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, Message, TelegramObject

CONFIRM = "privacy:confirm_all"
STALE = "Подтверждение уже не действует. Откройте «Приватность и удаление» заново."
_ACTION = "privacy_delete_action"
_OWNER = "privacy_delete_owner"
_UNTIL = "privacy_delete_until"
_PREVIOUS = "privacy_delete_previous"
_LIFETIME_SECONDS = 5 * 60


class DeletionStates(StatesGroup):
    confirming = State()


def private_owner(callback: CallbackQuery) -> bool:
    message = callback.message
    return (
        isinstance(message, Message)
        and message.chat.type == ChatType.PRIVATE
        and message.chat.id == callback.from_user.id
    )


async def discard_confirmation(state: FSMContext) -> None:
    """Return to the previous state without extending a pending question's lifetime."""
    if await state.get_state() != DeletionStates.confirming.state:
        return
    data = await state.get_data()
    previous = data.pop(_PREVIOUS, None)
    for key in (_ACTION, _OWNER, _UNTIL):
        data.pop(key, None)
    await state.set_data(data)
    await state.set_state(previous if isinstance(previous, str) else None)


async def prepare_confirmation(state: FSMContext, owner: UUID) -> str:
    await discard_confirmation(state)
    action = f"{CONFIRM}:{uuid4().hex}"
    await state.update_data(
        {
            _ACTION: action,
            _OWNER: str(owner),
            _UNTIL: int(time()) + _LIFETIME_SECONDS,
            _PREVIOUS: await state.get_state(),
        }
    )
    await state.set_state(DeletionStates.confirming)
    return action


async def consume_confirmation(state: FSMContext, action: str | None, owner: UUID) -> bool:
    # PostgresEventIsolation serializes updates for the same Telegram user.
    if await state.get_state() != DeletionStates.confirming.state:
        return False
    data = await state.get_data()
    if not action or not action.startswith(f"{CONFIRM}:") or action != data.get(_ACTION):
        # An old button must not invalidate a newer prompt.
        return False
    until = data.get(_UNTIL)
    await discard_confirmation(state)
    return isinstance(until, int) and time() < until and data.get(_OWNER) == str(owner)


class DeletionNavigation(BaseMiddleware):
    """Reject old buttons before the navigation handlers can discard a newer draft."""

    async def __call__(
        self,
        handler: Callable[[TelegramObject, dict[str, Any]], Awaitable[Any]],
        event: TelegramObject,
        data: dict[str, Any],
    ) -> Any:
        active = data.get("raw_state") == DeletionStates.confirming.state
        if isinstance(event, CallbackQuery) and (event.data or "").startswith(CONFIRM):
            if not active and private_owner(event):
                await event.answer(STALE, show_alert=True)
                return None
        elif active:
            if (
                isinstance(event, Message)
                and (event.text or event.caption)
                and not (event.text or "").lstrip().startswith("/")
            ):
                # Keep this screen through safety checks. A typed answer never
                # belongs to the interrupted practice, even if the button expired.
                return await handler(event, data)
            state: FSMContext = data["state"]
            await discard_confirmation(state)
            data["raw_state"] = await state.get_state()
        return await handler(event, data)
