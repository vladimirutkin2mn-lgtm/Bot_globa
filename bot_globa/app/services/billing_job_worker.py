"""Lease-based PostgreSQL billing job worker."""

import asyncio
import logging
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.db.models import (
    BillingJob,
    PaymentOrder,
    ProviderWebhookEvent,
    RefundRequest,
    Subscription,
)
from app.providers.payments.base import PermanentProviderError, UnknownProviderOutcomeError
from app.providers.payments.gateway import CreateCheckout, OneTimePaymentGateway
from app.providers.payments.refund_gateway import RefundGateway
from app.providers.payments.subscription_gateway import (
    CreateSubscriptionCheckout,
    SubscriptionGateway,
)
from app.services.checkout_service import (
    CheckoutRejectedError,
    ReceiptContactCipher,
    lock_one_time_checkout,
)
from app.services.payment_completion_service import PaymentCompletionService
from app.services.refund_reconciliation_service import RefundReconciliationService
from app.services.subscription_checkout_service import lock_subscription_checkout
from app.services.subscription_event_processor import SubscriptionEventProcessor

logger = logging.getLogger(__name__)
_SUBSCRIPTION_EVENT_PREFIXES = ("invoice.", "customer.subscription.")


class BillingJobWorker:
    def __init__(
        self,
        sessions: async_sessionmaker[AsyncSession],
        gateways: dict[str, OneTimePaymentGateway],
        completion: PaymentCompletionService,
        lease_seconds: int = 60,
        retry_base_seconds: int = 30,
        max_attempts: int = 10,
        public_base_url: str = "http://localhost:8000",
        receipt_cipher: ReceiptContactCipher | None = None,
        subscription_gateways: dict[str, SubscriptionGateway] | None = None,
        subscription_processor: SubscriptionEventProcessor | None = None,
        refund_gateways: dict[str, RefundGateway] | None = None,
        refund_processor: RefundReconciliationService | None = None,
    ) -> None:
        self._sessions, self._gateways, self._completion = sessions, gateways, completion
        self._lease, self._base, self._max = lease_seconds, retry_base_seconds, max_attempts
        self._public_base_url = public_base_url.rstrip("/")
        self._receipt_cipher = receipt_cipher
        self._subscription_gateways = subscription_gateways or {}
        self._subscription_processor = subscription_processor
        self._refund_gateways = refund_gateways or {}
        self._refund_processor = refund_processor

    async def claim_one(self, worker_id: str) -> tuple[UUID, UUID] | None:
        now = datetime.now(UTC)
        async with self._sessions.begin() as session:
            job = await session.scalar(
                select(BillingJob)
                .where(
                    BillingJob.available_at <= now,
                    or_(
                        BillingJob.status == "pending",
                        (BillingJob.status == "claimed") & (BillingJob.lease_until < now),
                    ),
                )
                .order_by(BillingJob.available_at, BillingJob.created_at)
                .with_for_update(skip_locked=True)
                .limit(1)
            )
            if not job:
                return None
            claim_id = uuid4()
            job.status, job.claimed_by, job.claimed_at = "claimed", worker_id, now
            job.claim_id = claim_id
            job.lease_until, job.attempt_count = (
                now + timedelta(seconds=self._lease),
                job.attempt_count + 1,
            )
            return job.id, claim_id

    async def run_once(self, worker_id: str) -> bool:
        claim = await self.claim_one(worker_id)
        if not claim:
            return False
        job_id, claim_id = claim
        try:
            await self._process(job_id, claim_id)
        except UnknownProviderOutcomeError:
            await self._retry(job_id, claim_id, "provider_unknown")
        except PermanentProviderError as exc:
            code = str(exc)
            if code not in {
                "unsupported_provider",
                "corrupt_receipt_contact",
                "subscription_processor_unavailable",
                "refund_processor_unavailable",
                "refund_not_found",
                "refund_payment_missing",
            }:
                code = "provider_validation"
            await self._manual(job_id, claim_id, code)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("billing_job_unexpected job_id=%s", job_id)
            await self._retry(job_id, claim_id, "unexpected_job_error")
        return True

    async def _process(self, job_id: UUID, claim_id: UUID) -> None:
        async with self._sessions() as session:
            job = await session.get(BillingJob, job_id)
            if not job:
                return
            job_type = job.job_type
            object_id = job.object_id

        if job_type == "subscription_renewal":
            await self._process_subscription_renewal(job_id, claim_id, UUID(object_id))
            return
        if job_type == "subscription_checkout_reconcile":
            await self._process_subscription_checkout(job_id, claim_id, UUID(object_id))
            return
        if job_type == "refund_reconciliation":
            await self._process_refund(job_id, claim_id, UUID(object_id))
            return
        if job_type == "webhook_processing":
            await self._process_webhook(job_id, claim_id, UUID(object_id))
            return

        async with self._sessions() as session:
            order = await session.get(PaymentOrder, UUID(object_id))
            if not order:
                raise PermanentProviderError()
            provider = order.provider
            checkout = order.provider_checkout_id
            order_id = order.id
            mode = order.mode
        # Older sweepers also enqueued generic jobs for subscription checkouts.
        if mode == "subscription_initial":
            await self._process_subscription_checkout(job_id, claim_id, order_id)
            return
        if mode != "one_time":
            raise PermanentProviderError("unsupported_checkout_mode")
        if provider not in self._gateways:
            raise PermanentProviderError("unsupported_provider")
        if not checkout:
            checkout = await self._retry_checkout_creation(order_id, job_id, claim_id)
        if not checkout:
            return
        payment = await self._gateways[provider].fetch_payment(checkout)
        await self._completion.complete_claimed(job_id, claim_id, order_id, payment)

    async def _process_webhook(self, job_id: UUID, claim_id: UUID, event_id: UUID) -> None:
        async with self._sessions() as session:
            event = await session.get(ProviderWebhookEvent, event_id)
            if not event:
                raise PermanentProviderError()
            if event.status == "manual_review":
                raise PermanentProviderError("webhook_manual_review")
            order = await session.scalar(
                select(PaymentOrder).where(
                    PaymentOrder.provider == event.provider,
                    (PaymentOrder.provider_checkout_id == event.provider_object_id)
                    | (PaymentOrder.provider_payment_id == event.provider_object_id),
                )
            )
            subscription_event = event.event_type.startswith(_SUBSCRIPTION_EVENT_PREFIXES) or (
                order is not None and order.mode.startswith("subscription")
            )
            provider = event.provider
            event_type = event.event_type
            object_id = event.provider_object_id

        if subscription_event:
            gateway, processor = self._subscription_components(provider)
            fact = await gateway.fetch_subscription_event(event_type, object_id)
            await processor.apply(fact)
            await self._complete_claim(job_id, claim_id, event_id)
            return
        if order is None:
            raise PermanentProviderError()
        if provider not in self._gateways:
            raise PermanentProviderError("unsupported_provider")
        checkout = order.provider_checkout_id
        if not checkout:
            checkout = await self._retry_checkout_creation(order.id, job_id, claim_id)
        if not checkout:
            return
        payment = await self._gateways[provider].fetch_payment(checkout)
        await self._completion.complete_claimed(job_id, claim_id, order.id, payment)

    async def _process_refund(self, job_id: UUID, claim_id: UUID, refund_request_id: UUID) -> None:
        async with self._sessions() as session:
            refund = await session.get(RefundRequest, refund_request_id)
            if refund is None:
                raise PermanentProviderError("refund_not_found")
            provider = refund.provider
        gateway = self._refund_gateways.get(provider)
        if gateway is None:
            raise PermanentProviderError("unsupported_provider")
        if self._refund_processor is None:
            raise PermanentProviderError("refund_processor_unavailable")
        await self._refund_processor.process_claimed(
            job_id,
            claim_id,
            refund_request_id,
            gateway,
        )

    async def _process_subscription_renewal(
        self, job_id: UUID, claim_id: UUID, subscription_id: UUID
    ) -> None:
        async with self._sessions() as session:
            subscription = await session.get(Subscription, subscription_id)
            if subscription is None:
                raise PermanentProviderError()
            provider = subscription.provider
            provider_subscription_id = subscription.provider_subscription_id
        gateway, processor = self._subscription_components(provider)
        fact = await gateway.fetch_subscription(provider_subscription_id)
        await processor.apply(fact)
        await self._complete_claim(job_id, claim_id)

    async def _process_subscription_checkout(
        self, job_id: UUID, claim_id: UUID, order_id: UUID
    ) -> None:
        async with self._sessions.begin() as session:
            order = await self._claimed_checkout(session, order_id, job_id, claim_id)
            if order is None:
                return
            provider = order.provider
            attempt = order.checkout_creation_attempt_id
            checkout_id = order.provider_checkout_id
            request = None if checkout_id else self._subscription_checkout_request(order)
        gateway, processor = self._subscription_components(provider)
        if request:
            try:
                hosted = await gateway.create_subscription_checkout(request)
            except (UnknownProviderOutcomeError, PermanentProviderError):
                # A failure from the previous attempt must not move a new order to review.
                async with self._sessions.begin() as session:
                    order = await self._claimed_checkout(session, order_id, job_id, claim_id)
                    if order is None or order.checkout_creation_attempt_id != attempt:
                        return
                raise
            async with self._sessions.begin() as session:
                order = await self._claimed_checkout(session, order_id, job_id, claim_id)
                if order is None or order.checkout_creation_attempt_id != attempt:
                    return
                if order.provider_checkout_id and order.provider_checkout_id != hosted.checkout_id:
                    raise PermanentProviderError("checkout_identity_mismatch")
                if order.status != "creating":
                    return
                order.provider_checkout_id = checkout_id = hosted.checkout_id
                order.checkout_url = hosted.url
                order.provider_status = hosted.status
                order.checkout_expires_at = hosted.expires_at
                order.provider_live_mode = hosted.live_mode
                order.status = "pending"
        if not checkout_id:
            raise PermanentProviderError("missing_checkout")
        fact = await gateway.fetch_subscription_event("checkout.session.completed", checkout_id)
        async with self._sessions.begin() as session:
            order = await self._claimed_checkout(session, order_id, job_id, claim_id)
            if (
                order is None
                or order.provider_checkout_id != checkout_id
                or order.checkout_creation_attempt_id != attempt
            ):
                return
        await processor.apply(fact)
        await self._complete_claim(job_id, claim_id)

    @staticmethod
    async def _claimed_checkout(
        session: AsyncSession, order_id: UUID, job_id: UUID, claim_id: UUID
    ) -> PaymentOrder | None:
        order = await lock_subscription_checkout(session, order_id)
        job = await session.get(BillingJob, job_id, with_for_update=True)
        if (
            job is None
            or job.status != "claimed"
            or job.claim_id != claim_id
            or job.lease_until is None
            or job.lease_until <= datetime.now(UTC)
            or job.job_type not in {"subscription_checkout_reconcile", "payment_reconciliation"}
            or job.object_id != str(order_id)
        ):
            return None
        if order is None or order.provider != job.provider:
            raise PermanentProviderError("subscription_checkout_unavailable")
        if order.status not in {"creating", "pending"}:
            # A webhook already settled the order during the provider request.
            job.status = "completed"
            job.claim_id = None
            job.lease_until = None
            return None
        if order.status == "pending" and not order.provider_checkout_id:
            raise PermanentProviderError("missing_checkout")
        return order

    def _subscription_components(
        self, provider: str
    ) -> tuple[SubscriptionGateway, SubscriptionEventProcessor]:
        gateway = self._subscription_gateways.get(provider)
        if gateway is None:
            raise PermanentProviderError("unsupported_provider")
        if self._subscription_processor is None:
            raise PermanentProviderError("subscription_processor_unavailable")
        return gateway, self._subscription_processor

    async def _complete_claim(
        self, job_id: UUID, claim_id: UUID, event_id: UUID | None = None
    ) -> bool:
        """Complete only an unexpired claim; lifecycle application itself is idempotent."""
        async with self._sessions.begin() as session:
            job = await session.scalar(
                select(BillingJob).where(BillingJob.id == job_id).with_for_update()
            )
            if (
                job is None
                or job.claim_id != claim_id
                or job.status != "claimed"
                or job.lease_until is None
                or job.lease_until <= datetime.now(UTC)
            ):
                return False
            event = (
                await session.get(ProviderWebhookEvent, event_id, with_for_update=True)
                if event_id is not None
                else None
            )
            if event is not None and (
                event.status == "manual_review"
                or event.last_error_code == "duplicate_payload_mismatch"
            ):
                job.status = "manual_review"
                job.last_error_code = "duplicate_payload_mismatch"
                job.claim_id = None
                job.lease_until = None
                return False
            job.status = "completed"
            job.last_error_code = None
            job.claim_id = None
            job.lease_until = None
            if event is not None:
                event.status = "completed"
                event.last_error_code = None
                event.processed_at = datetime.now(UTC)
            return True

    @staticmethod
    async def _one_time_retry(
        session: AsyncSession, order_id: UUID, job_id: UUID, claim_id: UUID
    ) -> PaymentOrder:
        order = await lock_one_time_checkout(session, order_id)
        job = await session.get(BillingJob, job_id, with_for_update=True)
        if (
            order is None
            or order.status not in {"creating", "pending"}
            or job is None
            or job.status != "claimed"
            or job.claim_id != claim_id
            or job.lease_until is None
            or job.lease_until <= datetime.now(UTC)
            or order.provider != job.provider
        ):
            raise PermanentProviderError("checkout_unavailable")
        return order

    async def _retry_checkout_creation(
        self, order_id: UUID, job_id: UUID, claim_id: UUID
    ) -> str | None:
        async with self._sessions.begin() as session:
            order = await self._one_time_retry(session, order_id, job_id, claim_id)
            if order.provider_checkout_id:
                return order.provider_checkout_id
            attempt = order.checkout_creation_attempt_id
            snapshot = order.commercial_snapshot
            contact = None
            if order.encrypted_receipt_contact:
                if self._receipt_cipher is None:
                    raise PermanentProviderError("receipt_cipher_missing")
                try:
                    contact = self._receipt_cipher.decrypt(order.encrypted_receipt_contact)
                except CheckoutRejectedError as exc:
                    raise PermanentProviderError("corrupt_receipt_contact") from exc
            request = CreateCheckout(
                str(order.id),
                order.product_code,
                order.product_version,
                order.amount_minor,
                order.currency,
                str(snapshot.get("price_reference", "")),
                order.idempotency_key or "",
                f"{self._public_base_url}/payments/return/{order.checkout_token}",
                f"{self._public_base_url}/payments/return/{order.checkout_token}",
                contact,
            )
            provider = order.provider
        try:
            hosted = await self._gateways[provider].create_checkout(request)
        except (UnknownProviderOutcomeError, PermanentProviderError):
            async with self._sessions.begin() as session:
                order = await self._one_time_retry(session, order_id, job_id, claim_id)
                if order.checkout_creation_attempt_id != attempt:
                    return None
            raise
        async with self._sessions.begin() as session:
            order = await self._one_time_retry(session, order_id, job_id, claim_id)
            if order.checkout_creation_attempt_id != attempt:
                return None
            if order.provider_checkout_id and order.provider_checkout_id != hosted.checkout_id:
                order.status, order.failure_code = "manual_review", "checkout_identity_mismatch"
                order.encrypted_receipt_contact = None
                raise PermanentProviderError("checkout_identity_mismatch")
            order.provider_checkout_id = hosted.checkout_id
            order.checkout_url = hosted.url
            order.provider_status = hosted.status
            order.checkout_expires_at = hosted.expires_at
            order.provider_live_mode = hosted.live_mode
            order.status = "pending"
            order.encrypted_receipt_contact = None
        return hosted.checkout_id

    def _subscription_checkout_request(self, order: PaymentOrder) -> CreateSubscriptionCheckout:
        snapshot = order.commercial_snapshot
        return CreateSubscriptionCheckout(
            user_id=order.user_id,
            order_id=order.id,
            product_code=order.product_code,
            product_version=order.product_version,
            amount_minor=order.amount_minor,
            currency=order.currency,
            credits=order.credits,
            price_reference=str(snapshot.get("price_reference", "")),
            market=order.market,
            consent_version=str(snapshot.get("consent_version", "")),
            idempotency_key=order.idempotency_key or "",
            success_url=f"{self._public_base_url}/payments/return/{order.checkout_token}",
            cancel_url=f"{self._public_base_url}/payments/return/{order.checkout_token}",
        )

    @staticmethod
    async def _lock_failure_target(
        session: AsyncSession, job_id: UUID, claim_id: UUID
    ) -> tuple[BillingJob | None, PaymentOrder | None]:
        # Match deletion and payment completion: order -> job -> webhook. Discover
        # the target without locking or caching the job, then recheck the claim.
        target = (
            await session.execute(
                select(BillingJob.job_type, BillingJob.object_id).where(
                    BillingJob.id == job_id, BillingJob.claim_id == claim_id
                )
            )
        ).one_or_none()
        if target is None:
            return None, None
        kind, object_id = target
        order = None
        if kind in {"payment_reconciliation", "subscription_checkout_reconcile"}:
            order = await session.get(PaymentOrder, UUID(object_id), with_for_update=True)
        elif kind == "webhook_processing":
            order = await session.scalar(
                select(PaymentOrder)
                .where(
                    ProviderWebhookEvent.id == UUID(object_id),
                    PaymentOrder.provider == ProviderWebhookEvent.provider,
                    (PaymentOrder.provider_checkout_id == ProviderWebhookEvent.provider_object_id)
                    | (PaymentOrder.provider_payment_id == ProviderWebhookEvent.provider_object_id),
                )
                .order_by(PaymentOrder.id)
                .with_for_update(of=PaymentOrder)
            )
        job = await session.get(BillingJob, job_id, with_for_update=True)
        if (
            job is None
            or job.claim_id != claim_id
            or job.status != "claimed"
            or job.lease_until is None
            or job.lease_until <= datetime.now(UTC)
            or job.job_type != kind
            or job.object_id != object_id
        ):
            return None, None
        return job, order

    async def _retry(self, job_id: UUID, claim_id: UUID, code: str) -> None:
        async with self._sessions.begin() as session:
            job, order = await self._lock_failure_target(session, job_id, claim_id)
            if job is None:
                return
            job.last_error_code, job.claimed_by, job.lease_until = code, None, None
            job.claim_id = None
            if job.attempt_count >= self._max:
                job.status = "manual_review"
                job.last_error_code = "retry_exhausted"
                await self._mark_related_manual(session, job, order, "retry_exhausted")
            else:
                job.status = "pending"
                job.available_at = datetime.now(UTC) + timedelta(
                    seconds=min(self._base * 2 ** (job.attempt_count - 1), 3600)
                )

    async def _manual(self, job_id: UUID, claim_id: UUID, code: str) -> None:
        async with self._sessions.begin() as session:
            job, order = await self._lock_failure_target(session, job_id, claim_id)
            if job is not None:
                job.status, job.last_error_code, job.lease_until = "manual_review", code, None
                job.claim_id = None
                await self._mark_related_manual(session, job, order, code)

    @staticmethod
    async def _mark_related_manual(
        session: AsyncSession, job: BillingJob, order: PaymentOrder | None, code: str
    ) -> None:
        if job.job_type == "refund_reconciliation":
            refund = await session.get(RefundRequest, UUID(job.object_id), with_for_update=True)
            if refund is not None and refund.status not in {"succeeded", "failed"}:
                refund.status = "manual_review"
                refund.failure_code = code
        elif job.job_type == "webhook_processing":
            event = await session.get(
                ProviderWebhookEvent, UUID(job.object_id), with_for_update=True
            )
            if event is None:
                return
            event.status = "manual_review"
            event.last_error_code = code
            if (
                order is None
                or order.provider != event.provider
                or event.provider_object_id
                not in (order.provider_checkout_id, order.provider_payment_id)
            ):
                return
        if order is not None and order.status in {"creating", "pending"}:
            order.status = "manual_review"
            order.failure_code = code
            order.encrypted_receipt_contact = None
