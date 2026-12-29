"""A retry after a reversal is a separate, priced user choice."""

import asyncio
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import pytest
from aiogram.fsm.context import FSMContext
from aiogram.fsm.storage.base import StorageKey
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import InlineKeyboardMarkup
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.bot.reading_refund_retry import offer_retry, take_retry
from app.db.models import CreditTransaction
from app.db.reading_models import Reading
from app.domain.reading_checkout_resume import ReadingCheckoutTarget
from app.services.credits_service import CreditsService, SpendOutcome
from app.services.monetized_reading import (
    MonetizedReadingResult,
    MonetizedReadingService,
)
from app.services.monetized_reading import (
    MonetizedReadingStatus as Status,
)
from tests.test_monetized_reading_postgres import PRICE, FailingPromotionStore, _ready_reading

pytestmark = pytest.mark.postgres
type Sessions = async_sessionmaker[AsyncSession]


async def test_only_a_fresh_confirmation_can_restart_a_reversed_spend(payment_db: Sessions) -> None:
    user, readings, reading = await _ready_reading(payment_db, telegram_user_id=951739)
    uid, rid = user.id, reading.id
    ledger = CreditsService(payment_db)
    await ledger.grant(uid, PRICE, "technical-retry")
    working = MonetizedReadingService(payment_db, ledger, readings, PRICE)
    broken = MonetizedReadingService(payment_db, ledger, FailingPromotionStore(readings), PRICE)

    # A synthetic retry cannot authorize a first purchase.
    assert (
        await working.unlock_full(rid, uid, retry_after_refund=uuid4())
    ).status is Status.NOT_FOUND
    failed = await broken.unlock_full(rid, uid)
    prior = failed.retry_after_refund
    assert prior is not None and failed.status is Status.TECHNICAL_FAILURE_REFUNDED
    assert (await working.unlock_full(rid, uid)).retry_after_refund == prior
    assert (
        await working.unlock_full(rid, uuid4(), retry_after_refund=prior)
    ).status is Status.NOT_FOUND
    again = await broken.unlock_full(rid, uid, retry_after_refund=prior)
    latest = again.retry_after_refund
    assert latest is not None and latest != prior
    stale = await working.unlock_full(rid, uid, retry_after_refund=prior)
    assert stale.status is Status.TECHNICAL_FAILURE_ALREADY_REFUNDED
    assert stale.retry_after_refund == latest and await ledger.balance(uid) == PRICE

    results = await asyncio.gather(
        *(working.unlock_full(rid, uid, retry_after_refund=latest) for _ in range(5))
    )
    assert all(r.status is Status.FULL_COMPLETED and r.result for r in results)
    assert sum(r.newly_unlocked for r in results) == 1
    assert not (await working.unlock_full(rid, uid)).newly_unlocked
    async with payment_db() as session:
        rows = (
            await session.scalars(
                select(CreditTransaction).where(CreditTransaction.reading_id == rid)
            )
        ).all()
    assert {t.reverses_transaction_id for t in rows if t.type == "refund"} == {prior, latest}
    assert len(rows) == 5 and sum(t.amount for t in rows) == -PRICE
    assert await ledger.balance(uid) == 0


async def test_stopped_retry_can_resume_but_old_charge_never_grants_access(
    payment_db: Sessions,
) -> None:
    user, readings, reading = await _ready_reading(payment_db, telegram_user_id=951740)
    uid, rid = user.id, reading.id
    ledger = CreditsService(payment_db)
    await ledger.grant(uid, PRICE, "recover-retry")
    broken = MonetizedReadingService(payment_db, ledger, FailingPromotionStore(readings), PRICE)
    previous = (await broken.unlock_full(rid, uid)).retry_after_refund
    assert previous is not None
    with pytest.raises(ValueError, match="refunded"):
        await readings.promote_full_access(rid, uid, PRICE, previous)
    costly = MonetizedReadingService(payment_db, ledger, readings, PRICE + 1)
    assert (await costly.unlock_full(rid, uid)).retry_after_refund == previous
    insufficient = await costly.unlock_full(rid, uid, retry_after_refund=previous)
    assert insufficient.status is Status.INSUFFICIENT_CREDITS and await ledger.balance(uid) == PRICE
    # Simulate a worker exit between the new debit and granting access.
    debit = await ledger.spend_reading(uid, rid, PRICE, retry_after_refund=previous)
    assert debit.outcome is SpendOutcome.SPENT and debit.transaction_id != previous
    result = await costly.unlock_full(rid, uid)
    assert result.status is Status.FULL_COMPLETED and result.newly_unlocked
    assert await ledger.balance(uid) == 0

    async with payment_db() as session:
        stored = await session.get(Reading, rid)
        assert stored and stored.cost_units == PRICE
        assert stored.full_access_transaction_id == debit.transaction_id


@pytest.mark.parametrize("new_price", [PRICE - 1, PRICE + 1])
async def test_interrupted_open_refunds_original_debit_after_price_change(
    payment_db: Sessions, new_price: int
) -> None:
    user, readings, reading = await _ready_reading(payment_db, telegram_user_id=951744)
    uid, rid = user.id, reading.id
    ledger = CreditsService(payment_db)
    await ledger.grant(uid, PRICE, "initial-rate")
    original = await ledger.spend_reading(uid, rid, PRICE)
    assert original.outcome is SpendOutcome.SPENT and original.transaction_id
    broken = MonetizedReadingService(payment_db, ledger, FailingPromotionStore(readings), new_price)
    result = await broken.unlock_full(rid, uid)
    assert result.status is Status.TECHNICAL_FAILURE_REFUNDED
    assert result.retry_after_refund == original.transaction_id
    assert await ledger.balance(uid) == PRICE


@pytest.mark.parametrize("with_story", [True, False])
async def test_retry_screen_is_single_use_scoped_and_explicit(
    payment_db: Sessions, with_story: bool
) -> None:
    user, readings, reading = await _ready_reading(payment_db, telegram_user_id=951741)
    ledger = CreditsService(payment_db)
    await ledger.grant(user.id, PRICE, "retry-token")
    broken = MonetizedReadingService(payment_db, ledger, FailingPromotionStore(readings), PRICE)
    failed = await broken.unlock_full(reading.id, user.id)
    target = ReadingCheckoutTarget(reading.id, "tarot_reader", uuid4() if with_story else None)
    state = FSMContext(storage=MemoryStorage(), key=StorageKey(bot_id=1, chat_id=2, user_id=2))
    with patch("app.bot.reading_refund_retry.show_screen", new_callable=AsyncMock) as screen:

        async def show() -> str:
            assert await offer_retry(AsyncMock(), state, failed, target, broken)
            assert screen.await_args is not None
            markup: InlineKeyboardMarkup = screen.await_args.kwargs["reply_markup"]
            button = markup.inline_keyboard[0][0]
            assert PRICE > 1 and button.text == "Открыть за 1 сеанс"
            data = button.callback_data
            assert data and len(data.encode()) <= 64 and str(failed.retry_after_refund) not in data
            return data

        first, second = await show(), await show()
        assert first != second and await take_retry(state, first) is None
        choice = await take_retry(state, second)
        assert choice and choice.target == target and choice.spend_id == failed.retry_after_refund
        assert choice.cost == PRICE and await take_retry(state, second) is None
        pending = MonetizedReadingResult(Status.TECHNICAL_FAILURE_REFUND_FAILED)
        assert await offer_retry(AsyncMock(), state, pending, target, broken)
        assert not await state.get_data()
        assert screen.await_args is not None
        assert "пока не подтверждён" in screen.await_args.args[2]
    assert await ledger.balance(user.id) == PRICE


async def test_leaving_the_confirmation_screen_invalidates_delayed_taps() -> None:
    from aiogram.types import CallbackQuery, Message, User

    from app.bot.reading_refund_retry import (
        RETRY_PREFIX,
        ReadingRetryNavigation,
        ReadingRetryStates,
    )

    state = FSMContext(storage=MemoryStorage(), key=StorageKey(bot_id=1, chat_id=2, user_id=2))
    token = RETRY_PREFIX + uuid4().hex
    target = ReadingCheckoutTarget(uuid4(), "love_oracle")
    for path in (
        "menu:more",
        "menu:privacy",
        "menu:balance",
        "menu:daily",
        "credits:refresh",
        "daily:settings",
        None,
    ):
        await state.set_state(ReadingRetryStates.confirming)
        await state.set_data(
            {
                "refund_retry": token,
                "retry_cost": 1,
                "resume_target": target.snapshot(),
                "reversed_spend": str(uuid4()),
            }
        )
        event = (
            CallbackQuery(
                id="navigation",
                from_user=User(id=2, is_bot=False, first_name="Test"),
                chat_instance="private",
                data=path,
            )
            if path
            else AsyncMock(spec=Message)
        )
        handler = AsyncMock()
        await ReadingRetryNavigation()(
            handler, event, {"state": state, "raw_state": await state.get_state()}
        )
        handler.assert_awaited_once()
        assert await take_retry(state, token) is None
        assert not await state.get_data()
