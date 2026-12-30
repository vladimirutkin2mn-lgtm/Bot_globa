"""A provider resume may still take effect after the user has deleted the account."""

import asyncio
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.config import Settings
from app.db.models import CreditTransaction, DeletionRenewal, Subscription, User
from app.providers.analytics import NoOpAnalyticsClient
from app.providers.payments.base import PermanentProviderError, UnknownProviderOutcomeError
from app.providers.payments.subscription_gateway import SubscriptionGateway, SubscriptionStateFact
from app.providers.payments.telegram_stars import TelegramStarsSubscriptionControl
from app.services.data_deletion import DataDeletionService
from app.services.deletion_renewals import DeletionRenewalWorker, StripeStop
from app.services.sensitive_content import AESGCMSensitiveContentCipher
from app.services.subscription_event_processor import SubscriptionEventProcessor
from app.services.subscription_lifecycle import SubscriptionLifecycleService
from app.services.subscription_management_service import (
    SubscriptionManagementOutcome as Outcome,
)
from app.services.subscription_management_service import (
    SubscriptionManagementService,
)
from tests.test_subscription_lifecycle_postgres import _paid, _user

pytestmark = pytest.mark.postgres


async def _scheduled(db: async_sessionmaker[AsyncSession], provider: str) -> Subscription:
    user = await _user(db)
    lifecycle = SubscriptionLifecycleService(db)
    start = datetime.now(UTC) - timedelta(days=1)
    end = start + timedelta(days=30)
    period = replace(
        _paid(period_start=start, period_end=end),
        provider=provider,
        currency="XTR" if provider == "telegram_stars" else "EUR",
    )
    await lifecycle.apply_paid_period(user, period)
    async with db() as session:
        sub = (await session.scalars(select(Subscription))).one()
    await lifecycle.record_cancel_at_period_end(user, sub.id, end)
    return await _current(db)


async def _current(db: async_sessionmaker[AsyncSession]) -> Subscription:
    async with db() as session:
        return (await session.scalars(select(Subscription))).one()


def _service(
    db: async_sessionmaker[AsyncSession],
    settings: Settings,
    sub: Subscription,
    *,
    enabled: bool = True,
    gateway_available: bool = True,
) -> tuple[SubscriptionManagementService, AsyncMock]:
    stripe = AsyncMock(spec=SubscriptionGateway)
    stars = AsyncMock(spec=TelegramStarsSubscriptionControl)
    control = SubscriptionManagementService(
        db,
        settings.model_copy(
            update={
                "billing_enabled": True,
                "subscriptions_enabled": enabled,
                "billing_kill_switch": False,
                "yookassa_recurring_enabled": True,
            }
        ),
        {"stripe": stripe} if gateway_available else {},
        SubscriptionEventProcessor(db, SubscriptionLifecycleService(db), 3),
        stars if gateway_available else None,
    )
    stripe.resume_subscription.return_value = SubscriptionStateFact(
        user_id=sub.user_id,
        provider="stripe",
        provider_subscription_id=sub.provider_subscription_id,
        status="active",
        current_period_start=sub.current_period_start,
        current_period_end=sub.current_period_end,
        cancel_at_period_end=False,
    )
    stars.set_subscription_canceled.return_value = None
    return control, (
        stars.set_subscription_canceled
        if sub.provider == "telegram_stars"
        else stripe.resume_subscription
    )


@pytest.mark.parametrize("provider", ["stripe", "telegram_stars"])
async def test_deletion_waits_for_late_resume_before_stopping_the_external_schedule(
    payment_db: async_sessionmaker[AsyncSession],
    settings: Settings,
    provider: str,
) -> None:
    sub = await _scheduled(payment_db, provider)
    control, remote = _service(payment_db, settings, sub)
    sent, release = asyncio.Event(), asyncio.Event()
    cipher = AESGCMSensitiveContentCipher(settings.content_encryption_key.get_secret_value())
    stripe = AsyncMock(spec=StripeStop)
    stars = AsyncMock(spec=TelegramStarsSubscriptionControl)
    if provider == "stripe":
        stripe.cancel_deleted_subscription.return_value = replace(
            remote.return_value, cancel_at_period_end=True
        )
    worker = DeletionRenewalWorker(payment_db, cipher, stripe, stars)
    query = select(DeletionRenewal).where(DeletionRenewal.subscription_id == sub.id)

    async def due() -> None:
        async with payment_db.begin() as session:
            pending = (await session.scalars(query)).one()
            assert pending.state == "pending" and pending.reason == "resume_unsettled"
            assert pending.confirmed_at is None
            assert (pending.recipient is not None) == (provider == "telegram_stars")
            pending.available_at = datetime.now(UTC) - timedelta(seconds=1)

    async def late_success(*args: object, **kwargs: object) -> object:
        sent.set()
        await release.wait()
        return remote.return_value

    remote.side_effect = late_success
    async with asyncio.timeout(10):
        task = asyncio.create_task(control.resume(sub.user_id, sub.id))
        try:
            await sent.wait()
            observed = await _current(payment_db)
            # Deletion must finish while the provider request is blocked outside DB locks.
            async with payment_db() as session:
                await DataDeletionService(
                    session, NoOpAnalyticsClient(), renewal_cipher=cipher
                ).delete_account(sub.user_id)
            await due()
            await worker.run_once()
            stripe.cancel_deleted_subscription.assert_not_awaited()
            stars.set_subscription_canceled.assert_not_awaited()
        finally:
            release.set()
            result = await task
    assert result is Outcome.NOT_FOUND
    assert observed.unsettled_resumes == 1
    finish = await _current(payment_db)
    assert finish.unsettled_resumes == 0 and finish.status == "canceled"
    await due()
    assert await worker.run_once()
    assert not await worker.run_once()
    if provider == "stripe":
        stripe.cancel_deleted_subscription.assert_awaited_once()
    else:
        stars.set_subscription_canceled.assert_awaited_once()
        assert stars.set_subscription_canceled.await_args_list[0].kwargs == {"is_canceled": True}
    async with payment_db() as session:
        review = (await session.scalars(query)).one()
        assert review.state == "confirmed" and review.confirmed_at is not None
        assert review.recipient is None
        assert await session.scalar(select(func.count()).select_from(CreditTransaction)) == 1
    assert await control.resume(sub.user_id, sub.id) is Outcome.NOT_FOUND
    remote.assert_awaited_once()


@pytest.mark.parametrize("provider", ["stripe", "telegram_stars", "yookassa"])
async def test_resume_uses_no_external_marker_for_local_or_unavailable_gateway(
    payment_db: async_sessionmaker[AsyncSession],
    settings: Settings,
    provider: str,
) -> None:
    sub = await _scheduled(payment_db, provider)
    control, remote = _service(payment_db, settings, sub)
    assert await control.resume(uuid4(), sub.id) is Outcome.NOT_FOUND
    disabled, _ = _service(payment_db, settings, sub, enabled=False)
    assert await disabled.resume(sub.user_id, sub.id) is Outcome.UNAVAILABLE
    if provider != "yookassa":
        missing, _ = _service(payment_db, settings, sub, gateway_available=False)
        assert await missing.resume(sub.user_id, sub.id) is Outcome.UNAVAILABLE
    assert (await _current(payment_db)).unsettled_resumes == 0
    assert await control.resume(sub.user_id, sub.id) is Outcome.UPDATED
    assert await control.resume(sub.user_id, sub.id) is Outcome.ALREADY_SET
    resumed = await _current(payment_db)
    assert resumed.status == "active" and resumed.unsettled_resumes == 0
    if provider == "telegram_stars":
        async with payment_db() as session:
            user = await session.get(User, sub.user_id)
            assert user and user.telegram_user_id
        remote.assert_awaited_once_with(
            user.telegram_user_id, sub.provider_subscription_id, is_canceled=False
        )
    elif provider == "stripe":
        remote.assert_awaited_once_with(sub.provider_subscription_id)
    else:
        remote.assert_not_awaited()


@pytest.mark.parametrize("provider", ["stripe", "telegram_stars"])
async def test_retry_success_does_not_clear_a_previous_ambiguous_resume(
    payment_db: async_sessionmaker[AsyncSession],
    settings: Settings,
    provider: str,
) -> None:
    sub = await _scheduled(payment_db, provider)
    control, remote = _service(payment_db, settings, sub)
    remote.side_effect = [UnknownProviderOutcomeError(), remote.return_value]
    assert await control.resume(sub.user_id, sub.id) is Outcome.UNAVAILABLE
    assert (await _current(payment_db)).unsettled_resumes == 1
    assert await control.resume(sub.user_id, sub.id) is Outcome.UPDATED
    assert (await _current(payment_db)).unsettled_resumes == 1
    assert remote.await_count == 2


@pytest.mark.parametrize("field", ["user_id", "provider", "provider_subscription_id"])
async def test_conflicting_resume_identity_never_reaches_the_lifecycle(
    payment_db: async_sessionmaker[AsyncSession], settings: Settings, field: str
) -> None:
    sub = await _scheduled(payment_db, "stripe")
    control, remote = _service(payment_db, settings, sub)
    remote.return_value = replace(
        remote.return_value, **{field: uuid4() if field == "user_id" else "other"}
    )
    assert await control.resume(sub.user_id, sub.id) is Outcome.UNAVAILABLE
    current = await _current(payment_db)
    assert current.status == "cancel_at_period_end" and current.unsettled_resumes == 1


@pytest.mark.parametrize("provider", ["stripe", "telegram_stars"])
async def test_rejection_clears_only_its_marker_but_interruption_retains_one(
    payment_db: async_sessionmaker[AsyncSession],
    settings: Settings,
    provider: str,
) -> None:
    sub = await _scheduled(payment_db, provider)
    control, remote = _service(payment_db, settings, sub)
    remote.side_effect = [PermanentProviderError(), asyncio.CancelledError()]
    assert await control.resume(sub.user_id, sub.id) is Outcome.UNAVAILABLE
    assert (await _current(payment_db)).unsettled_resumes == 0
    with pytest.raises(asyncio.CancelledError):
        await control.resume(sub.user_id, sub.id)
    current = await _current(payment_db)
    assert current.status == "cancel_at_period_end" and current.unsettled_resumes == 1


async def test_unknown_stripe_status_does_not_confirm_resume(
    payment_db: async_sessionmaker[AsyncSession],
    settings: Settings,
) -> None:
    sub = await _scheduled(payment_db, "stripe")
    control, remote = _service(payment_db, settings, sub)
    remote.return_value = replace(remote.return_value, status="unknown")
    assert await control.resume(sub.user_id, sub.id) is Outcome.UNAVAILABLE
    current = await _current(payment_db)
    assert current.status == "cancel_at_period_end" and current.unsettled_resumes == 1


@pytest.mark.parametrize(
    "case", ["active", "wrong_subscription", "wrong_owner", "too_early", "valid"]
)
async def test_manual_stop_requires_provider_confirmation(
    payment_db: async_sessionmaker[AsyncSession], settings: Settings, case: str
) -> None:
    sub = await _scheduled(payment_db, "stripe")
    await SubscriptionLifecycleService(payment_db).record_resumed(sub.user_id, sub.id)
    stripe = AsyncMock(spec=SubscriptionGateway)
    stripe.cancel_subscription.return_value = SubscriptionStateFact(
        user_id=uuid4() if case == "wrong_owner" else sub.user_id,
        provider="stripe",
        provider_subscription_id="another"
        if case == "wrong_subscription"
        else sub.provider_subscription_id,
        status="active",
        current_period_start=sub.current_period_start,
        current_period_end=sub.current_period_start
        if case == "too_early"
        else sub.current_period_end,
        cancel_at_period_end=case != "active",
    )
    control = SubscriptionManagementService(
        payment_db,
        settings.model_copy(
            update={
                "billing_enabled": True,
                "subscriptions_enabled": True,
                "billing_kill_switch": False,
            }
        ),
        {"stripe": stripe},
        SubscriptionEventProcessor(payment_db, SubscriptionLifecycleService(payment_db), 3),
    )
    result = await control.cancel(sub.user_id, sub.id)
    stripe.cancel_subscription.assert_awaited_once()
    if case == "valid":
        assert result == Outcome.UPDATED
        assert (await _current(payment_db)).status == "cancel_at_period_end"
    else:
        assert result == Outcome.UNAVAILABLE
        assert (await _current(payment_db)).status == "active"


@pytest.mark.parametrize("provider", ["telegram_stars", "stripe", "yookassa"])
@pytest.mark.parametrize("kill", [True, False])
async def test_pausing_sales_leaves_only_stops_and_respects_emergency_switch(
    payment_db: async_sessionmaker[AsyncSession], settings: Settings, provider: str, kill: bool
) -> None:
    sub = await _scheduled(payment_db, provider)
    await SubscriptionLifecycleService(payment_db).record_resumed(sub.user_id, sub.id)
    stars = AsyncMock(spec=TelegramStarsSubscriptionControl)
    stripe = AsyncMock(spec=SubscriptionGateway)
    stripe.cancel_subscription.return_value = SubscriptionStateFact(
        user_id=sub.user_id,
        provider="stripe",
        provider_subscription_id=sub.provider_subscription_id,
        status="active",
        current_period_start=sub.current_period_start,
        current_period_end=sub.current_period_end,
        cancel_at_period_end=True,
    )
    control = SubscriptionManagementService(
        payment_db,
        settings.model_copy(
            update={
                "billing_enabled": True,
                "subscriptions_enabled": False,
                "billing_kill_switch": kill,
                "yookassa_recurring_enabled": False,
            }
        ),
        {"stripe": stripe},
        SubscriptionEventProcessor(payment_db, SubscriptionLifecycleService(payment_db), 3),
        stars,
    )
    assert not control.can_resume
    result = await control.cancel(sub.user_id, sub.id)
    assert result == (Outcome.UNAVAILABLE if kill else Outcome.UPDATED)
    if not kill:
        assert await control.resume(sub.user_id, sub.id) == Outcome.UNAVAILABLE
    stripe.resume_subscription.assert_not_awaited()
    if not kill and provider == "telegram_stars":
        stars.set_subscription_canceled.assert_awaited_once()
        assert stars.set_subscription_canceled.await_args.kwargs == {"is_canceled": True}
    else:
        stars.set_subscription_canceled.assert_not_awaited()
    assert stripe.cancel_subscription.await_count == int(not kill and provider == "stripe")
    stored = await _current(payment_db)
    assert stored.status == ("active" if kill else "cancel_at_period_end")


@pytest.mark.parametrize(
    "error", [TimeoutError, UnknownProviderOutcomeError, PermanentProviderError]
)
async def test_stars_manual_stop_failure_never_claims_success_and_retry_is_possible(
    payment_db: async_sessionmaker[AsyncSession], settings: Settings, error: type[Exception]
) -> None:
    sub = await _scheduled(payment_db, "telegram_stars")
    await SubscriptionLifecycleService(payment_db).record_resumed(sub.user_id, sub.id)
    control, remote = _service(payment_db, settings, sub, enabled=False)
    remote.side_effect = [error(), None]
    assert await control.cancel(sub.user_id, sub.id) == Outcome.UNAVAILABLE
    assert (await _current(payment_db)).status == "active"
    assert await control.cancel(sub.user_id, sub.id) == Outcome.UPDATED
    assert (await _current(payment_db)).status == "cancel_at_period_end"
    assert remote.await_count == 2
    assert all(call.kwargs == {"is_canceled": True} for call in remote.await_args_list)
