"""A deleted account or a superseded claim can never publish an old hosted checkout."""

import asyncio
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.db.models import (
    BillingJob,
    BillingOutboxEvent,
    CreditTransaction,
    DeletionRenewal,
    PaymentOrder,
)
from app.domain.billing import BillingCatalog
from app.providers.analytics import NoOpAnalyticsClient
from app.providers.payments.base import (
    PaymentProviderName,
    PermanentProviderError,
    UnknownProviderOutcomeError,
)
from app.providers.payments.gateway import HostedCheckout
from app.providers.payments.subscription_gateway import (
    CreateSubscriptionCheckout,
    HostedSubscriptionCheckout,
)
from app.services.billing_job_worker import BillingJobWorker
from app.services.data_deletion import DataDeletionOutcome, DataDeletionService
from app.services.payment_completion_service import PaymentCompletionService
from app.services.payment_reconciliation_service import PaymentReconciliationSweeper
from app.services.subscription_checkout_service import (
    SubscriptionCheckoutRejectedError,
    SubscriptionCheckoutService,
)
from app.services.subscription_event_processor import SubscriptionEventProcessor
from tests.payment_postgres_helpers import FakeGateway, create_claimed_job, create_order
from tests.test_subscription_checkout_postgres import FakeSubscriptionGateway, create_user, settings

pytestmark = pytest.mark.postgres


async def _delete(sessions: async_sessionmaker[AsyncSession], owner: UUID) -> None:
    # A second transaction must be able to finish deletion during the provider call.
    async with asyncio.timeout(10), sessions() as session:
        deletion = DataDeletionService(session, NoOpAnalyticsClient())
        assert await deletion.delete_account(owner) is DataDeletionOutcome.DELETED


def _service(
    sessions: async_sessionmaker[AsyncSession], gateway: FakeSubscriptionGateway
) -> SubscriptionCheckoutService:
    config = settings()
    return SubscriptionCheckoutService(
        sessions, config, BillingCatalog(config), {PaymentProviderName.STRIPE: gateway}
    )


@pytest.mark.parametrize("unknown", [False, True])
async def test_deleted_user_never_receives_a_late_checkout(
    payment_db: async_sessionmaker[AsyncSession], unknown: bool
) -> None:
    owner = await create_user(payment_db)

    class LateGateway(FakeSubscriptionGateway):
        async def create_subscription_checkout(
            self, request: CreateSubscriptionCheckout
        ) -> HostedSubscriptionCheckout:
            await _delete(payment_db, owner)
            if unknown:
                raise UnknownProviderOutcomeError
            return await super().create_subscription_checkout(request)

    with pytest.raises(SubscriptionCheckoutRejectedError):
        await _service(payment_db, LateGateway()).create_checkout(
            owner, "subscription_monthly", "INTERNATIONAL", "EUR"
        )
    async with payment_db() as session:
        order = await session.scalar(select(PaymentOrder))
        assert order and order.status == "cancelled" and order.checkout_url is None
        assert (
            await session.scalar(
                select(BillingOutboxEvent).where(
                    BillingOutboxEvent.event_type == "subscription_checkout_started"
                )
            )
            is None
        )


@pytest.mark.parametrize(
    "when",
    [
        "deleted_before",
        "deleted_during",
        "deleted_legacy",
        "deleted_after_fetch",
        "reclaimed",
        "expired",
        "replaced",
        "replaced_error",
        "live",
    ],
)
async def test_reconciliation_requires_a_live_claim_and_the_same_checkout_attempt(
    payment_db: async_sessionmaker[AsyncSession], when: str
) -> None:
    owner = await create_user(payment_db)
    first = FakeSubscriptionGateway(unknown=True)
    result = await _service(payment_db, first).create_checkout(
        owner, "subscription_monthly", "INTERNATIONAL", "EUR"
    )

    class RetryGateway(FakeSubscriptionGateway):
        async def create_subscription_checkout(
            self, request: CreateSubscriptionCheckout
        ) -> HostedSubscriptionCheckout:
            assert request.idempotency_key == first.calls[0].idempotency_key
            if when in {"deleted_during", "deleted_legacy"}:
                await _delete(payment_db, owner)
            elif when in {"reclaimed", "expired", "replaced", "replaced_error"}:
                async with asyncio.timeout(10), payment_db.begin() as session:
                    order = await session.get(PaymentOrder, result.order_id, with_for_update=True)
                    job = await session.scalar(select(BillingJob).with_for_update())
                    assert order and job
                    if when == "reclaimed":
                        job.claim_id = uuid4()
                    elif when == "expired":
                        job.lease_until = datetime.now(UTC) - timedelta(seconds=1)
                    else:
                        order.checkout_creation_attempt_id = uuid4()
                if when == "replaced_error":
                    self.calls.append(request)
                    raise PermanentProviderError()
            return await super().create_subscription_checkout(request)

    gateway = RetryGateway()

    async def _fetch(event_type: str, object_id: str) -> None:
        assert event_type == "checkout.session.completed"
        assert object_id == "cs_subscription_one"
        if when == "deleted_after_fetch":
            await _delete(payment_db, owner)

    fetch = AsyncMock(side_effect=_fetch)
    processor = AsyncMock(spec=SubscriptionEventProcessor)
    worker = BillingJobWorker(
        payment_db,
        {},
        PaymentCompletionService(payment_db),
        subscription_gateways={"stripe": gateway},
        subscription_processor=processor,
    )
    if when == "deleted_legacy":
        async with payment_db.begin() as session:
            legacy = (await session.scalars(select(BillingJob))).one()
            legacy.job_type = "payment_reconciliation"
            legacy.idempotency_key = f"reconcile:{result.order_id}"
    claim = await worker.claim_one("test")
    assert claim is not None
    if when == "deleted_before":
        await _delete(payment_db, owner)
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(gateway, "fetch_subscription_event", fetch)
        await worker._process(*claim)

    async with payment_db() as session:
        order = await session.get(PaymentOrder, result.order_id)
        job = await session.get(BillingJob, claim[0])
        assert order and job
        assert await session.scalar(select(CreditTransaction.id)) is None
        assert len(gateway.calls) == (0 if when == "deleted_before" else 1)
        if when == "live":
            assert order.status == "pending" and order.checkout_url
            assert job.status == "completed"
            processor.apply.assert_awaited_once()
            return
        assert order.checkout_url is None
        if when == "deleted_after_fetch":
            fetch.assert_awaited_once()
            assert order.provider_checkout_id == "cs_subscription_one"
        else:
            fetch.assert_not_awaited()
            assert order.provider_checkout_id is None
        assert order.status == ("cancelled" if when.startswith("deleted") else "creating")
        if when.startswith("deleted"):
            assert job.status == "manual_review" and job.last_error_code == "user_deleted"
            review = await session.scalar(
                select(DeletionRenewal).where(DeletionRenewal.order_id == result.order_id)
            )
            assert review and review.state == "manual_review"
            assert review.reason == "unsettled_initial" and review.recipient is None
            assert review.source_status == (
                "pending" if when == "deleted_after_fetch" else "creating"
            )
        processor.apply.assert_not_awaited()


@pytest.mark.parametrize("path", ["return", "sweep"])
async def test_initial_checkouts_do_not_start_generic_jobs(
    payment_db: async_sessionmaker[AsyncSession], path: str
) -> None:
    _, initial = await create_order(payment_db, checkout_id="test-initial")
    _, renewal = await create_order(payment_db, checkout_id="test-renew")
    async with payment_db.begin() as session:
        for order_id, mode in (
            (initial, "subscription_initial"),
            (renewal, "subscription_renewal"),
        ):
            order = await session.get(PaymentOrder, order_id)
            assert order
            order.mode = mode
            order.updated_at = datetime.now(UTC) - timedelta(hours=1)
    sweeper = PaymentReconciliationSweeper(payment_db, 1)
    if path == "return":
        assert await sweeper.enqueue_order(initial)
        assert not await sweeper.enqueue_order(renewal)
    else:
        assert await sweeper.enqueue_stale() == 1
    assert not await sweeper.enqueue_order(initial)
    async with payment_db() as session:
        job = (await session.scalars(select(BillingJob))).one()
        assert job.job_type == "subscription_checkout_reconcile"
        assert job.idempotency_key == f"subscription:checkout:reconcile:{initial}"


async def test_deleted_one_time_retry_cannot_restore_link(
    payment_db: async_sessionmaker[AsyncSession],
) -> None:
    owner, order_id = await create_order(payment_db, status="creating")
    async with payment_db.begin() as session:
        pending = await session.get(PaymentOrder, order_id)
        assert pending
        pending.provider_checkout_id = None
    job_id, claim_id, _ = await create_claimed_job(payment_db, order_id)
    gateway = FakeGateway()
    hosted = HostedCheckout("checkout", "https://test.invalid/late", "pending")

    async def late(_request: object) -> object:
        await _delete(payment_db, owner)
        return hosted

    worker = BillingJobWorker(payment_db, {"stripe": gateway}, PaymentCompletionService(payment_db))
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(gateway, "create_checkout", AsyncMock(side_effect=late))
        with pytest.raises(PermanentProviderError):
            await worker._process(job_id, claim_id)
    async with payment_db() as session:
        order = await session.get(PaymentOrder, order_id)
        assert order and order.status == "cancelled" and order.checkout_url is None
        assert order.provider_checkout_id is None and gateway.fetches == 0


@pytest.mark.parametrize("failed", [True, False])
async def test_old_one_time_retry_cannot_put_new_attempt_in_review(
    payment_db: async_sessionmaker[AsyncSession], failed: bool
) -> None:
    _, order_id = await create_order(payment_db, status="creating")
    async with payment_db.begin() as session:
        pending = await session.get(PaymentOrder, order_id)
        assert pending
        pending.provider_checkout_id = None
    job_id, claim_id, _ = await create_claimed_job(payment_db, order_id)
    gateway = FakeGateway()

    async def late(_request: object) -> object:
        async with payment_db.begin() as session:
            order = await session.get(PaymentOrder, order_id, with_for_update=True)
            assert order
            order.checkout_creation_attempt_id = uuid4()
        if failed:
            raise PermanentProviderError
        return HostedCheckout("old", "https://test.invalid/old", "pending")

    worker = BillingJobWorker(payment_db, {"stripe": gateway}, PaymentCompletionService(payment_db))
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(gateway, "create_checkout", AsyncMock(side_effect=late))
        await worker._process(job_id, claim_id)
    async with payment_db() as session:
        order = await session.get(PaymentOrder, order_id)
        assert order and order.status == "creating" and order.checkout_url is None
        assert order.provider_checkout_id is None and gateway.fetches == 0
