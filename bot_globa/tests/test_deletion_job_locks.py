"""Failure handlers must not take the billing locks in reverse deletion order."""

import asyncio

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.db.models import BillingJob, PaymentOrder, ProviderWebhookEvent, User
from app.providers.analytics import NoOpAnalyticsClient
from app.services.billing_job_worker import BillingJobWorker
from app.services.data_deletion import DataDeletionOutcome, DataDeletionService
from app.services.payment_completion_service import PaymentCompletionService
from tests.payment_postgres_helpers import create_claimed_job, create_order
from tests.test_deleted_subscription_checkout import _service
from tests.test_subscription_checkout_postgres import FakeSubscriptionGateway, create_user

pytestmark = pytest.mark.postgres


@pytest.mark.parametrize("kind", ["subscription", "payment", "webhook"])
@pytest.mark.parametrize("retry", [False, True])
async def test_failure_waiting_on_order_does_not_block_account_deletion(
    payment_db: async_sessionmaker[AsyncSession], kind: str, retry: bool
) -> None:
    worker = BillingJobWorker(payment_db, {}, PaymentCompletionService(payment_db), max_attempts=1)
    event_id = None
    if kind == "subscription":
        owner = await create_user(payment_db)
        result = await _service(payment_db, FakeSubscriptionGateway(unknown=True)).create_checkout(
            owner, "subscription_monthly", "INTERNATIONAL", "EUR"
        )
        order_id = result.order_id
        claim = await worker.claim_one("test")
        assert claim is not None
        job_id, claim_id = claim
    else:
        owner, order_id = await create_order(payment_db, checkout_id="checkout")
        job_id, claim_id, event_id = await create_claimed_job(
            payment_db, order_id, webhook=kind == "webhook"
        )

    # Pause deletion after the first two locks. Wait for an actual blocked
    # PostgreSQL backend, then let deletion request the job and event locks.
    fail = worker._retry if retry else worker._manual
    async with asyncio.timeout(10), asyncio.TaskGroup() as tasks, payment_db() as session:
        await session.get(User, owner, with_for_update=True)
        await session.get(PaymentOrder, order_id, with_for_update=True)
        failure = tasks.create_task(fail(job_id, claim_id, "provider_error"))
        blocked = text(
            "SELECT EXISTS (SELECT 1 FROM pg_locks WHERE NOT granted "
            "AND pg_backend_pid() = ANY(pg_blocking_pids(pid)))"
        )
        while not await session.scalar(blocked):
            assert not failure.done(), "worker skipped the locked order"
            await asyncio.sleep(0.01)
        deletion = DataDeletionService(session, NoOpAnalyticsClient())
        assert await deletion.delete_account(owner) is DataDeletionOutcome.DELETED

    async with payment_db() as session:
        order = await session.get(PaymentOrder, order_id)
        job = await session.get(BillingJob, job_id)
        assert order and order.status == "cancelled"
        assert job and job.claim_id is None and job.last_error_code == "user_deleted"
        if event_id:
            event = await session.get(ProviderWebhookEvent, event_id)
            assert event and event.last_error_code == "user_deleted"


async def test_webhook_failure_still_marks_the_matching_order(
    payment_db: async_sessionmaker[AsyncSession],
) -> None:
    _, order_id = await create_order(payment_db, payment_id="payment")
    job_id, claim_id, event_id = await create_claimed_job(
        payment_db, order_id, webhook=True, checkout_id="payment"
    )
    assert event_id is not None
    worker = BillingJobWorker(payment_db, {}, PaymentCompletionService(payment_db))
    await worker._manual(job_id, claim_id, "provider_error")
    async with payment_db() as session:
        order = await session.get(PaymentOrder, order_id)
        event = await session.get(ProviderWebhookEvent, event_id)
        assert order and order.status == "manual_review" and order.failure_code == "provider_error"
        assert (
            event and event.status == "manual_review" and event.last_error_code == "provider_error"
        )
