"""The first debit and the transition to full access may belong to different requests."""

import asyncio
from uuid import UUID

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.services.credits_service import CreditsService, SpendOutcome, SpendResult
from app.services.monetized_reading import MonetizedReadingService, MonetizedReadingStatus
from app.services.numa_reading_funnel_signal import (
    ReadingFunnelOutcome,
    consume_reading_funnel_signal,
)
from tests.test_monetized_reading_postgres import PRICE, _ready_reading

pytestmark = pytest.mark.postgres


async def test_only_the_request_granting_access_counts_the_unlock(
    payment_db: async_sessionmaker[AsyncSession],
) -> None:
    user, readings, reading = await _ready_reading(payment_db, telegram_user_id=895431)
    charged, resume = asyncio.Event(), asyncio.Event()

    class DelayedCredits(CreditsService):
        async def spend_reading(
            self,
            user_id: UUID,
            reading_id: UUID,
            amount: int,
            *,
            retry_after_refund: UUID | None = None,
            allow_new_spend: bool = True,
        ) -> SpendResult:
            spent = await super().spend_reading(
                user_id,
                reading_id,
                amount,
                retry_after_refund=retry_after_refund,
                allow_new_spend=allow_new_spend,
            )
            if spent.outcome is SpendOutcome.SPENT:
                charged.set()
                await resume.wait()
            return spent

    credits = DelayedCredits(payment_db)
    await credits.grant(user.id, PRICE, "parallel-open")
    service = MonetizedReadingService(payment_db, credits, readings, PRICE)

    async def open_and_check() -> bool:
        result = await service.unlock_full(reading.id, user.id)
        signal = consume_reading_funnel_signal()
        assert result.status is MonetizedReadingStatus.FULL_COMPLETED and result.result
        assert (signal is not None) == result.newly_unlocked
        if signal is not None:
            assert signal.outcome is ReadingFunnelOutcome.FULL_UNLOCKED
        return result.newly_unlocked

    async with asyncio.timeout(10), asyncio.TaskGroup() as group:
        first = group.create_task(open_and_check())
        await charged.wait()
        # The second request must recover an existing debit without charging again.
        second = await open_and_check()
        resume.set()
    assert second and not first.result()
    assert not await open_and_check()
    assert await credits.balance(user.id) == 0
