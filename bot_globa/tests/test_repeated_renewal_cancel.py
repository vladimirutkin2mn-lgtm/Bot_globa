"""Stopping a resumed renewal must work again in the same paid period."""

from datetime import timedelta

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.config import Settings
from app.db.models import BillingOutboxEvent, CreditTransaction
from app.services.subscription_lifecycle import CancellationOutcome, SubscriptionLifecycleService
from app.services.subscription_management_service import SubscriptionManagementOutcome
from tests.test_deletion_resume_race import _current, _scheduled, _service
from tests.test_subscription_lifecycle_postgres import _paid

pytestmark = pytest.mark.postgres


@pytest.mark.parametrize("provider", ["yookassa", "telegram_stars"])
async def test_resume_then_stop_in_same_period_preserves_the_stop_and_paid_credits(
    payment_db: async_sessionmaker[AsyncSession], settings: Settings, provider: str
) -> None:
    sub = await _scheduled(payment_db, provider)
    control, _ = _service(payment_db, settings, sub)
    assert await control.resume(sub.user_id, sub.id) == SubscriptionManagementOutcome.UPDATED
    assert await control.cancel(sub.user_id, sub.id) == SubscriptionManagementOutcome.UPDATED
    assert await control.cancel(sub.user_id, sub.id) == SubscriptionManagementOutcome.ALREADY_SET
    stopped = await _current(payment_db)
    assert stopped.status == "cancel_at_period_end"
    assert stopped.cancel_at == sub.current_period_end
    assert stopped.unsettled_resumes == 0
    assert stopped.cancel_at is not None
    assert (
        await SubscriptionLifecycleService(payment_db).enqueue_due_renewals(now=stopped.cancel_at)
        == 0
    )
    async with payment_db() as session:
        assert (
            await session.scalar(
                select(func.count()).where(
                    BillingOutboxEvent.event_type == "subscription_cancel_scheduled"
                )
            )
            == 1
        )
        assert list(await session.scalars(select(CreditTransaction.amount))) == [30]


async def test_cancel_in_next_paid_period_creates_its_own_event(
    payment_db: async_sessionmaker[AsyncSession],
) -> None:
    sub = await _scheduled(payment_db, "stripe")
    lifecycle = SubscriptionLifecycleService(payment_db)
    end = sub.current_period_end
    assert end is not None
    assert await lifecycle.record_resumed(sub.user_id, sub.id) == CancellationOutcome.UPDATED
    next_end = end + timedelta(days=30)
    await lifecycle.apply_paid_period(
        sub.user_id,
        _paid(
            invoice_id="next-invoice",
            payment_id="next-payment",
            period_start=end,
            period_end=next_end,
        ),
    )
    assert (
        await lifecycle.record_cancel_at_period_end(sub.user_id, sub.id, next_end)
        == CancellationOutcome.UPDATED
    )
    async with payment_db() as session:
        keys = await session.scalars(
            select(BillingOutboxEvent.idempotency_key).where(
                BillingOutboxEvent.event_type == "subscription_cancel_scheduled"
            )
        )
        assert set(keys) == {
            f"subscription_cancel_scheduled:{sub.id}:{boundary.isoformat()}"
            for boundary in (end, next_end)
        }
