"""A queued YooKassa renewal must recheck permission before making a charge."""

import asyncio
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.config import Settings
from app.db.models import Subscription, User
from app.providers.analytics import NoOpAnalyticsClient
from app.providers.payments.base import PermanentProviderError
from app.providers.payments.subscription_gateway import RenewSubscription, SubscriptionProviderFact
from app.providers.payments.yookassa_gateway import YooKassaGateway
from app.providers.payments.yookassa_subscription_gateway import YooKassaSubscriptionGateway
from app.services.data_deletion import DataDeletionService
from app.services.subscription_event_processor import SubscriptionEventProcessor
from app.services.subscription_lifecycle import SubscriptionLifecycleService
from tests.test_yookassa_subscription_lifecycle_postgres import _checkout_order, _paid

pytestmark = pytest.mark.postgres


async def _scheduled(
    sessions: async_sessionmaker[AsyncSession], *, future: bool = False
) -> Subscription:
    user_id, order_id = await _checkout_order(sessions)
    boundary = datetime.now(UTC) + timedelta(minutes=5 if future else -5)
    start = boundary - timedelta(days=30)
    fact = replace(_paid(user_id, order_id), period_start=start, paid_at=start, period_end=boundary)
    lifecycle = SubscriptionLifecycleService(sessions)
    assert await SubscriptionEventProcessor(sessions, lifecycle, grace_period_days=3).apply(fact)
    assert await lifecycle.enqueue_due_renewals() == 1
    async with sessions() as session:
        return (await session.scalars(select(Subscription))).one()


@pytest.mark.parametrize("status", ["cancel_at_period_end", "canceled", "paused", "unpaid"])
async def test_scheduled_renewal_cannot_charge_after_cancellation(
    payment_db: async_sessionmaker[AsyncSession], settings: Settings, status: str
) -> None:
    sub = await _scheduled(payment_db)
    async with payment_db.begin() as session:
        stored = await session.get(Subscription, sub.id)
        assert stored is not None and stored.encrypted_payment_method is not None
        stored.status = status
    provider = AsyncMock(spec=YooKassaGateway)
    gateway = YooKassaSubscriptionGateway(payment_db, settings, provider)
    with pytest.raises(PermanentProviderError, match="subscription_renewal_unavailable"):
        await gateway.fetch_subscription(sub.provider_subscription_id)
    provider.renew_subscription.assert_not_awaited()


@pytest.mark.parametrize("change", ["deletion", "owner_inactive", "period_advanced"])
async def test_stale_request_is_rejected_after_local_snapshot(
    payment_db: async_sessionmaker[AsyncSession],
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
    change: str,
) -> None:
    sub = await _scheduled(payment_db)
    provider = AsyncMock(spec=YooKassaGateway)
    gateway = YooKassaSubscriptionGateway(payment_db, settings, provider)
    dispatch = gateway.renew_subscription

    async def race(request: RenewSubscription) -> SubscriptionProviderFact:
        assert request.encrypted_payment_method
        if change == "deletion":
            async with payment_db() as session:
                await DataDeletionService(session, NoOpAnalyticsClient()).delete_account(
                    sub.user_id
                )
        else:
            async with payment_db.begin() as session:
                if change == "owner_inactive":
                    owner = await session.get(User, sub.user_id)
                    assert owner is not None
                    owner.privacy_status = "deleted"
                else:
                    stored = await session.get(Subscription, sub.id)
                    assert stored is not None
                    stored.current_period_end = request.period_end
        return await dispatch(request)

    monkeypatch.setattr(gateway, "renew_subscription", race)
    with pytest.raises(PermanentProviderError, match="subscription_renewal_unavailable"):
        await gateway.fetch_subscription(sub.provider_subscription_id)
    provider.renew_subscription.assert_not_awaited()


async def test_reconciling_existing_payment_stays_possible_after_cancellation(
    payment_db: async_sessionmaker[AsyncSession], settings: Settings
) -> None:
    sub = await _scheduled(payment_db, future=True)
    assert sub.current_period_end
    await SubscriptionLifecycleService(payment_db).record_cancel_at_period_end(
        sub.user_id, sub.id, sub.current_period_end
    )
    provider = AsyncMock(spec=YooKassaGateway)
    gateway = YooKassaSubscriptionGateway(payment_db, settings, provider)
    await gateway.fetch_subscription(sub.provider_subscription_id)
    provider.fetch_subscription_event.assert_awaited_once_with(
        "payment.reconciliation", "payment-initial"
    )
    provider.renew_subscription.assert_not_awaited()


async def test_eligible_renewal_retry_keeps_the_same_provider_key(
    payment_db: async_sessionmaker[AsyncSession], settings: Settings
) -> None:
    sub = await _scheduled(payment_db)
    provider = AsyncMock(spec=YooKassaGateway)
    gateway = YooKassaSubscriptionGateway(payment_db, settings, provider)
    await gateway.fetch_subscription(sub.provider_subscription_id)
    await gateway.fetch_subscription(sub.provider_subscription_id)
    assert sub.current_period_end and provider.renew_subscription.await_count == 2
    boundary = sub.current_period_end.astimezone(UTC).isoformat()
    expected = f"subscription:renewal:{sub.id}:{boundary}:payment:v1"
    for call in provider.renew_subscription.await_args_list:
        assert call.args[0].idempotency_key == expected


async def test_renewal_cannot_pass_an_in_progress_owner_deletion(
    payment_db: async_sessionmaker[AsyncSession], settings: Settings
) -> None:
    sub = await _scheduled(payment_db)
    provider = AsyncMock(spec=YooKassaGateway)
    gateway = YooKassaSubscriptionGateway(payment_db, settings, provider)
    async with payment_db.begin() as deleting:
        owner = await deleting.get(User, sub.user_id, with_for_update=True)
        assert owner is not None
        owner.privacy_status = "deleted"
        await deleting.flush()
        renewal = asyncio.create_task(gateway.fetch_subscription(sub.provider_subscription_id))
        # Release the owner lock only once the other transaction is waiting for us,
        # or the old implementation has already dispatched the stale request.
        blocked = text(
            "SELECT EXISTS (SELECT 1 FROM pg_locks "
            "WHERE NOT granted AND pg_backend_pid() = ANY(pg_blocking_pids(pid)))"
        )
        async with asyncio.timeout(10):
            while not renewal.done() and not await deleting.scalar(blocked):
                await asyncio.wait({renewal}, timeout=0.01)
    with pytest.raises(PermanentProviderError, match="subscription_renewal_unavailable"):
        await asyncio.wait_for(renewal, timeout=10)
    provider.renew_subscription.assert_not_awaited()
