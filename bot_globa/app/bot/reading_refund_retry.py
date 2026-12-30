"""A separate one-use decision after a technical credit reversal."""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any
from uuid import UUID, uuid4

from aiogram import BaseMiddleware
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
    TelegramObject,
)

from app.bot.reading_offer import SESSION_TERMS, USE_SESSION
from app.bot.scene_media import Scene
from app.bot.screen import show_screen
from app.domain.reading_checkout_resume import ReadingCheckoutTarget, reading_target_from_snapshot
from app.services.monetized_reading import (
    MonetizedReadingResult,
    MonetizedReadingService,
    MonetizedReadingStatus,
)

RETRY_PREFIX = "reading:retry:"
STALE_RETRY = "Эта кнопка устарела. Откройте разбор снова через «Мои разборы»."


class ReadingRetryStates(StatesGroup):
    confirming = State()


class ReadingRetryNavigation(BaseMiddleware):
    """Invalidate an outstanding debit prompt even on screens that preserve other FSM data."""

    async def __call__(
        self,
        handler: Callable[[TelegramObject, dict[str, Any]], Awaitable[Any]],
        event: TelegramObject,
        data: dict[str, Any],
    ) -> Any:
        if data.get("raw_state") == ReadingRetryStates.confirming.state and not (
            isinstance(event, CallbackQuery) and (event.data or "").startswith(RETRY_PREFIX)
        ):
            await data["state"].clear()
            data["raw_state"] = None
        return await handler(event, data)


@dataclass(frozen=True)
class RetryChoice:
    target: ReadingCheckoutTarget
    spend_id: UUID
    cost: int


def _back_to_readings() -> InlineKeyboardButton:
    return InlineKeyboardButton(text="← Мои разборы", callback_data="menu:readings")


async def retry_unavailable(message: Message) -> None:
    await message.answer(
        STALE_RETRY, reply_markup=InlineKeyboardMarkup(inline_keyboard=[[_back_to_readings()]])
    )


async def offer_retry(
    message: Message,
    state: FSMContext,
    result: MonetizedReadingResult,
    target: ReadingCheckoutTarget,
    service: MonetizedReadingService,
) -> bool:
    if result.status is MonetizedReadingStatus.TECHNICAL_FAILURE_REFUND_FAILED:
        await show_screen(
            message,
            Scene.GENERATION_FAILED,
            "Возврат пока не подтверждён. Проверьте баланс и напишите в /paysupport.",
            state=state,
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[[_back_to_readings()]]),
        )
        return True
    if (
        result.status
        not in (
            MonetizedReadingStatus.TECHNICAL_FAILURE_REFUNDED,
            MonetizedReadingStatus.TECHNICAL_FAILURE_ALREADY_REFUNDED,
        )
        or result.retry_after_refund is None
    ):
        return False
    cost = service.price_credits
    token = RETRY_PREFIX + uuid4().hex
    await state.set_data(
        {
            "refund_retry": token,
            "resume_target": target.snapshot(),
            "reversed_spend": str(result.retry_after_refund),
            "retry_cost": cost,
        }
    )
    await state.set_state(ReadingRetryStates.confirming)
    # The balance screen counts complete sessions. The raw cost is private
    # and is retained above only to invalidate a confirmation after repricing.
    await show_screen(
        message,
        Scene.GENERATION_FAILED,
        "Полный разбор не открылся. Списание за эту попытку вернули на баланс.\n\n"
        "Разбор сохранён. Можно попробовать открыть его снова или вернуться к нему позже.\n\n"
        f"{SESSION_TERMS}",
        state=state,
        reply_markup=InlineKeyboardMarkup(
            inline_keyboard=[
                [InlineKeyboardButton(text=USE_SESSION, callback_data=token)],
                [_back_to_readings()],
            ]
        ),
    )
    return True


async def take_retry(state: FSMContext, callback_data: str | None) -> RetryChoice | None:
    # Private updates are serialized by PostgresEventIsolation. The ledger independently
    # enforces the exact reversal being retried, including after a process restart.
    if (
        not callback_data
        or not callback_data.startswith(RETRY_PREFIX)
        or await state.get_state() != ReadingRetryStates.confirming.state
    ):
        return None
    data = await state.get_data()
    if data.get("refund_retry") != callback_data:
        return None
    await state.clear()
    target = reading_target_from_snapshot(data)
    cost, previous = data.get("retry_cost"), data.get("reversed_spend")
    if not target or type(cost) is not int or cost < 1 or not isinstance(previous, str):
        return None
    try:
        return RetryChoice(target, UUID(previous), cost)
    except ValueError:
        return None
