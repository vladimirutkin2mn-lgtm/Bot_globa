"""Merchant-managed YooKassa subscription orchestration for the billing worker."""

from dataclasses import replace
from datetime import UTC, datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.config import Settings
from app.db.models import PaymentOrder, Subscription, User
from app.providers.payments.base import PermanentProviderError
from app.providers.payments.subscription_gateway import (
    CreateSubscriptionCheckout,
    HostedSubscriptionCheckout,
    RenewSubscription,
    SubscriptionProviderFact,
    SubscriptionStateFact,
    next_month_boundary,
)
from app.providers.payments.yookassa_gateway import YooKassaGateway


class YooKassaSubscriptionGateway:
    """Build deterministic renewals from durable state; delegate provider I/O."""

    def __init__(
        self,
        sessions: async_sessionmaker[AsyncSession],
        settings: Settings,
        gateway: YooKassaGateway,
    ) -> None:
        self._sessions = sessions
        self._settings = settings
        self._gateway = gateway

    async def create_subscription_checkout(
        self, request: CreateSubscriptionCheckout
    ) -> HostedSubscriptionCheckout:
        recurring_request = replace(
            request,
            receipt_contact=request.receipt_contact
            or self._settings.yookassa_receipt_email
            or None,
        )
        return await self._gateway.create_subscription_checkout(recurring_request)

    async def renew_subscription(self, request: RenewSubscription) -> SubscriptionProviderFact:
        # A queued job may have built this request before cancellation or deletion.
        # Recheck the same boundary and method, then release the DB before provider I/O.
        async with self._sessions() as session:
            # Wait for any in-flight owner deletion in the lifecycle's lock order.
            privacy = await session.scalar(
                select(User.privacy_status)
                .where(User.id == request.user_id)
                .with_for_update(read=True)
            )
            if privacy != "active":
                raise PermanentProviderError("subscription_renewal_unavailable")
            method = await session.scalar(
                select(Subscription.encrypted_payment_method)
                .where(
                    Subscription.user_id == request.user_id,
                    Subscription.id == request.subscription_id,
                    Subscription.provider == "yookassa",
                    Subscription.provider_subscription_id == request.provider_subscription_id,
                    Subscription.status.in_(("active", "past_due")),
                    Subscription.cancel_at.is_(None),
                    Subscription.canceled_at.is_(None),
                    Subscription.current_period_end == request.period_start,
                )
                .with_for_update(read=True)
            )
        if not method or method != request.encrypted_payment_method:
            raise PermanentProviderError("subscription_renewal_unavailable")
        return await self._gateway.renew_subscription(request)

    async def fetch_subscription_event(
        self, event_type: str, object_id: str
    ) -> SubscriptionProviderFact:
        return await self._gateway.fetch_subscription_event(event_type, object_id)

    async def fetch_subscription(self, subscription_id: str) -> SubscriptionProviderFact:
        async with self._sessions() as session:
            subscription = await session.scalar(
                select(Subscription).where(
                    Subscription.provider == "yookassa",
                    Subscription.provider_subscription_id == subscription_id,
                )
            )
            if subscription is None or subscription.current_period_end is None:
                raise PermanentProviderError("subscription_not_found")
            order = (
                await session.get(PaymentOrder, subscription.last_order_id)
                if subscription.last_order_id is not None
                else None
            )
            if order is None:
                raise PermanentProviderError("subscription_order_missing")
            orders = list(
                (
                    await session.scalars(
                        select(PaymentOrder)
                        .where(PaymentOrder.subscription_id == subscription.id)
                        .order_by(PaymentOrder.created_at.desc())
                    )
                ).all()
            )
            if all(candidate.id != order.id for candidate in orders):
                orders.insert(0, order)
            current_period_end = subscription.current_period_end.astimezone(UTC)
            provider_payment_id = order.provider_payment_id
            snapshot = dict(order.commercial_snapshot)
            receipt_label = next(
                (
                    label
                    for candidate in orders
                    if (label := _receipt_label(candidate.commercial_snapshot)) is not None
                ),
                None,
            )
            renewal = RenewSubscription(
                user_id=subscription.user_id,
                subscription_id=subscription.id,
                provider_subscription_id=subscription.provider_subscription_id,
                product_code=subscription.product_code,
                product_version=subscription.product_version,
                amount_minor=order.amount_minor,
                currency=order.currency,
                credits=order.credits,
                price_reference=str(snapshot.get("price_reference", "")),
                market=order.market,
                consent_version=subscription.consent_version,
                period_start=current_period_end,
                period_end=next_month_boundary(current_period_end),
                idempotency_key=(
                    f"subscription:renewal:{subscription.id}:"
                    f"{current_period_end.isoformat()}:payment:v1"
                ),
                encrypted_payment_method=subscription.encrypted_payment_method,
                receipt_contact=self._settings.yookassa_receipt_email or None,
                receipt_label=receipt_label,
            )
        if current_period_end > datetime.now(UTC):
            if not provider_payment_id:
                raise PermanentProviderError("subscription_payment_missing")
            return await self._gateway.fetch_subscription_event(
                "payment.reconciliation", provider_payment_id
            )
        return await self.renew_subscription(renewal)

    async def cancel_subscription(self, subscription_id: str) -> SubscriptionStateFact:
        return await self._state(subscription_id, cancel_at_period_end=True)

    async def resume_subscription(self, subscription_id: str) -> SubscriptionStateFact:
        return await self._state(subscription_id, cancel_at_period_end=False)

    async def _state(
        self, subscription_id: str, *, cancel_at_period_end: bool
    ) -> SubscriptionStateFact:
        async with self._sessions() as session:
            subscription = await session.scalar(
                select(Subscription).where(
                    Subscription.provider == "yookassa",
                    Subscription.provider_subscription_id == subscription_id,
                )
            )
            if subscription is None:
                raise PermanentProviderError("subscription_not_found")
            return SubscriptionStateFact(
                user_id=subscription.user_id,
                provider="yookassa",
                provider_subscription_id=subscription.provider_subscription_id,
                status="active",
                current_period_start=subscription.current_period_start,
                current_period_end=subscription.current_period_end,
                cancel_at_period_end=cancel_at_period_end,
                canceled_at=None,
            )


def _receipt_label(snapshot: object) -> str | None:
    if not isinstance(snapshot, dict):
        return None
    value = snapshot.get("receipt_label")
    return value.strip() if isinstance(value, str) and value.strip() else None
