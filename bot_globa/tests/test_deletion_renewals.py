"""The local tombstone, provider acknowledgement and remaining access are separate facts."""

import asyncio
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, Mock
from uuid import UUID, uuid4

import pytest
from sqlalchemy import delete, func, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.db.models import (
    BillingCustomer,
    BillingJob,
    CreditTransaction,
    DeletionRenewal,
    PaymentOrder,
    Subscription,
    User,
)
from app.providers.analytics import NoOpAnalyticsClient
from app.providers.payments.base import ProviderStateMismatchError, UnknownProviderOutcomeError
from app.providers.payments.subscription_gateway import SubscriptionStateFact
from app.services.data_deletion import DataDeletionOutcome, DataDeletionService
from app.services.deletion_renewals import DeletionRenewalWorker, expire_recipients
from app.services.sensitive_content import AESGCMSensitiveContentCipher
from scripts.numa_deletion_renewals import renewal_counts
from tests.test_stripe_subscription_gateway import gateway, invoice_value, subscription_value

pytestmark = pytest.mark.postgres
type DB = async_sessionmaker[AsyncSession]
_CIPHER = AESGCMSensitiveContentCipher("isolated-test")
_STARS = "telegram_stars"


async def _create(
    db: DB, provider: str, status: str = "active", *, telegram_id: int = 764234183
) -> Subscription:
    async with db.begin() as session:
        owner = User(first_name="Test", telegram_user_id=telegram_id)
        session.add(owner)
        await session.flush()
        customer = BillingCustomer(
            user_id=owner.id, provider=provider, provider_customer_id=str(uuid4())
        )
        session.add(customer)
        await session.flush()
        sub = Subscription(
            user_id=owner.id,
            provider=provider,
            billing_customer_id=customer.id,
            provider_subscription_id=str(uuid4()),
            status=status,
            product_code="subscription_monthly",
            product_version=1,
            consent_version="test",
            consented_at=datetime.now(UTC),
        )
        session.add(sub)
        await session.flush()
        return sub


async def _erase(db: DB, owner: UUID) -> DataDeletionOutcome:
    async with db() as session:
        return await DataDeletionService(
            session, NoOpAnalyticsClient(), renewal_cipher=_CIPHER
        ).delete_account(owner)


async def _task(db: DB) -> DeletionRenewal:
    async with db() as session:
        return (await session.scalars(select(DeletionRenewal))).one()


async def _due(db: DB) -> None:
    async with db.begin() as session:
        await session.execute(update(DeletionRenewal).values(available_at=datetime.now(UTC)))


def _fact(sub: Subscription, stopped: bool = True) -> SubscriptionStateFact:
    return SubscriptionStateFact(
        sub.user_id, sub.provider, sub.provider_subscription_id, "active", None, None, stopped
    )


@pytest.mark.parametrize(
    "status",
    ["active", "canceled", "past_due", "paused", "cancel_at_period_end", "incomplete", "unpaid"],
)
async def test_external_stop_survives_repeated_erasure(payment_db: DB, status: str) -> None:
    sub = await _create(payment_db, "stripe", status)
    first, second = await asyncio.gather(*(_erase(payment_db, sub.user_id) for _ in range(2)))
    assert {first, second} == {DataDeletionOutcome.DELETED, DataDeletionOutcome.ALREADY_DELETED}
    original = await _task(payment_db)
    assert original.source_status == status and original.state == "pending"
    assert original.subscription_id == sub.id and original.recipient is None
    stripe = AsyncMock()
    stripe.cancel_deleted_subscription.return_value = _fact(sub)
    worker = DeletionRenewalWorker(payment_db, _CIPHER, stripe, None)
    assert await worker.run_once()
    assert not await worker.run_once()
    stripe.cancel_deleted_subscription.assert_awaited_once_with(
        sub.provider_subscription_id, sub.user_id, f"delete-renewal:{original.id}"
    )
    assert (await _task(payment_db)).state == "confirmed"


async def test_timeout_retries_only_the_same_stop_then_hands_off(payment_db: DB) -> None:
    sub = await _create(payment_db, "stripe")
    await _erase(payment_db, sub.user_id)
    stripe = AsyncMock()
    stripe.cancel_deleted_subscription.side_effect = TimeoutError("private-provider-response")
    worker = DeletionRenewalWorker(payment_db, _CIPHER, stripe, None)
    for _ in range(3):
        await _due(payment_db)
        assert await worker.run_once()
        assert not await worker.run_once()
    calls = stripe.cancel_deleted_subscription.await_args_list
    assert len(calls) == 3 and calls[0] == calls[1] == calls[2]
    task = await _task(payment_db)
    assert task.state == "manual_review" and task.reason == "unknown_outcome"
    assert task.confirmed_at is None


@pytest.mark.parametrize("case", ["missing", "wrong_owner", "still_active"])
async def test_no_confirmation_without_matching_fact(payment_db: DB, case: str) -> None:
    sub = await _create(payment_db, "stripe")
    await _erase(payment_db, sub.user_id)
    if case == "wrong_owner":
        sub.user_id = uuid4()
    stripe = AsyncMock()
    stripe.cancel_deleted_subscription.return_value = _fact(sub, case != "still_active")
    worker = DeletionRenewalWorker(payment_db, _CIPHER, None if case == "missing" else stripe, None)
    assert await worker.run_once()
    task = await _task(payment_db)
    assert task.state == "manual_review" and task.confirmed_at is None


async def test_stars_outside_locks_and_stale_lease_cannot_overwrite_result(payment_db: DB) -> None:
    sub = await _create(payment_db, _STARS)
    await _erase(payment_db, sub.user_id)
    task = await _task(payment_db)
    assert task.recipient and b"764234183" not in task.recipient
    started, release = asyncio.Event(), asyncio.Event()
    stars = AsyncMock()

    async def stop(*args: object, **kwargs: object) -> None:
        if not started.is_set():
            started.set()
            await asyncio.wait_for(release.wait(), 10)
            raise TimeoutError

    stars.set_subscription_canceled.side_effect = stop
    worker = DeletionRenewalWorker(payment_db, _CIPHER, None, stars)
    previous = asyncio.create_task(worker.run_once())
    try:
        await asyncio.wait_for(started.wait(), 5)
        assert not await worker.run_once()
        async with payment_db.begin() as session:
            # The network call must not hold any of these locks.
            assert await session.get(User, sub.user_id, with_for_update={"nowait": True})
            assert await session.get(Subscription, sub.id, with_for_update={"nowait": True})
            assert await session.get(DeletionRenewal, task.id, with_for_update={"nowait": True})
        await _due(payment_db)
        assert await worker.run_once()
    finally:
        release.set()
        await previous
    stars.set_subscription_canceled.assert_awaited_with(
        764234183, sub.provider_subscription_id, is_canceled=True
    )
    task = await _task(payment_db)
    assert task.state == "confirmed" and task.attempts == 2 and task.recipient is None


@pytest.mark.parametrize(
    "case", ["expired", "purge", "malformed", "unavailable", "encrypt", "swapped", "changed_charge"]
)
async def test_stars_fail_closed_and_clear_recipient(payment_db: DB, case: str) -> None:
    sub = await _create(payment_db, _STARS)
    if case == "encrypt":
        bad = Mock()
        bad.encrypt_json.side_effect = RuntimeError("private")
        async with payment_db() as session:
            await DataDeletionService(
                session, NoOpAnalyticsClient(), renewal_cipher=bad
            ).delete_account(sub.user_id)
    else:
        await _erase(payment_db, sub.user_id)
    async with payment_db.begin() as session:
        task = (await session.scalars(select(DeletionRenewal))).one()
        if case in {"expired", "purge"}:
            task.expires_at = datetime.now(UTC) - timedelta(seconds=1)
        if case == "malformed":
            task.recipient = b"malformed"
        if case == "changed_charge":
            await session.execute(
                update(Subscription)
                .where(Subscription.id == sub.id)
                .values(provider_subscription_id="changed")
            )
        if case == "swapped":
            task.id = uuid4()
    if case == "purge":
        await expire_recipients(payment_db, 1)
        assert (await _task(payment_db)).recipient is None
    stars = AsyncMock()
    worker = DeletionRenewalWorker(
        payment_db, _CIPHER, None, None if case == "unavailable" else stars
    )
    await worker.run_once()
    stars.set_subscription_canceled.assert_not_awaited()
    task = await _task(payment_db)
    assert task.state == "manual_review" and task.recipient is None and not task.confirmed_at
    async with payment_db() as session:
        user = await session.get(User, sub.user_id)
        assert user and user.telegram_user_id is None and user.privacy_status == "deleted"


async def test_unsettled_resume_delays_stop_until_provider_returns(payment_db: DB) -> None:
    sub = await _create(payment_db, _STARS)
    async with payment_db.begin() as session:
        await session.execute(update(Subscription).values(unsettled_resumes=1))
    await _erase(payment_db, sub.user_id)
    stars = AsyncMock()
    worker = DeletionRenewalWorker(payment_db, _CIPHER, None, stars)
    assert await worker.run_once()
    stars.set_subscription_canceled.assert_not_awaited()
    task = await _task(payment_db)
    assert task.state == "pending" and task.attempts == 0 and task.recipient
    async with payment_db.begin() as session:
        await session.execute(update(Subscription).values(unsettled_resumes=0))
    await _due(payment_db)
    assert await worker.run_once()
    assert (await _task(payment_db)).state == "confirmed"


@pytest.mark.parametrize("job_state", ["pending", "claimed", "retry"])
async def test_stop_local_jobs_without_creating_a_new_charge(
    payment_db: DB, job_state: str
) -> None:
    sub = await _create(payment_db, "yookassa")
    async with payment_db.begin() as session:
        session.add(
            BillingJob(
                provider=sub.provider,
                object_type="subscription",
                object_id=str(sub.id),
                job_type="subscription_renewal",
                status="pending" if job_state == "retry" else job_state,
                claim_id=uuid4() if job_state == "claimed" else None,
                attempt_count=int(job_state != "pending"),
                idempotency_key=str(uuid4()),
            )
        )
    await _erase(payment_db, sub.user_id)
    async with payment_db() as session:
        job = (await session.scalars(select(BillingJob))).one()
        assert job.status == "manual_review" and job.claim_id is None
        assert await session.scalar(select(func.count()).select_from(CreditTransaction)) == 0
        tasks = list(await session.scalars(select(DeletionRenewal)))
        assert len(tasks) == int(job_state != "pending")
        assert all(t.state == "manual_review" for t in tasks)


@pytest.mark.parametrize("mode", ["one_time", "subscription_initial"])
async def test_initial_checkout_is_only_a_review_not_a_charge(payment_db: DB, mode: str) -> None:
    async with payment_db.begin() as session:
        user = User(first_name="Test", telegram_user_id=111200)
        session.add(user)
        await session.flush()
        order = PaymentOrder(
            user_id=user.id,
            provider="stripe",
            product_code="subscription_monthly"
            if mode == "subscription_initial"
            else "reading_single",
            status="pending",
            mode=mode,
            credits=5,
            amount_minor=500,
            currency="EUR",
            market="INTERNATIONAL",
            provider_checkout_id=str(uuid4()),
            checkout_url="https://test.invalid/",
            idempotency_key=str(uuid4()),
            commercial_snapshot={},
        )
        session.add(order)
    await _erase(payment_db, user.id)
    async with payment_db() as session:
        row = await session.get(PaymentOrder, order.id)
        assert row and row.status == "cancelled" and row.checkout_url is None
        tasks = list(await session.scalars(select(DeletionRenewal)))
        if mode == "subscription_initial":
            assert len(tasks) == 1 and tasks[0].order_id == order.id
            assert tasks[0].state == "manual_review" and tasks[0].reason == "unsettled_initial"
        else:
            assert not tasks
    async with payment_db() as session:
        counts = await renewal_counts(session)
        if mode == "subscription_initial":
            assert len(counts) == 1 and counts[0]["source"] == "initial_order"
            assert counts[0]["state"] == "manual_review"
        else:
            assert not counts


async def test_stripe_checks_owner_and_sends_only_a_keyed_cancellation() -> None:
    owner = uuid4()
    sub = subscription_value({"user_id": str(owner)})
    adapter, client = gateway(invoice_value(sub), sub)
    update_remote = Mock(return_value={**sub, "cancel_at_period_end": True})
    with pytest.MonkeyPatch.context() as patch:
        retrieve = Mock(return_value=sub)
        patch.setattr(client.subscriptions, "retrieve", retrieve)
        patch.setattr(client.subscriptions, "update", update_remote)
        with pytest.raises(ProviderStateMismatchError):
            await adapter.cancel_deleted_subscription("sub_1", uuid4(), "stop-key")
        retrieve.assert_called_once_with("sub_1", params={})
        update_remote.assert_not_called()
        fact = await adapter.cancel_deleted_subscription("sub_1", owner, "stop-key")
        assert fact.cancel_at_period_end
        update_remote.assert_called_once_with(
            "sub_1", {"cancel_at_period_end": True}, options={"idempotency_key": "stop-key"}
        )
        sub["status"] = "canceled"
        await adapter.cancel_deleted_subscription("sub_1", owner, "stop-key")
        assert update_remote.call_count == 1


@pytest.mark.parametrize("malformed_before", [True, False])
async def test_stripe_stop_rejects_string_cancel_flag(malformed_before: bool) -> None:
    owner = uuid4()
    sub = subscription_value({"user_id": str(owner)})
    if malformed_before:
        sub["cancel_at_period_end"] = "false"
    adapter, client = gateway(invoice_value(sub), sub)
    change = Mock(return_value={**sub, "cancel_at_period_end": "false"})
    with pytest.MonkeyPatch.context() as patch:
        retrieve = Mock(return_value=sub)
        patch.setattr(client.subscriptions, "retrieve", retrieve)
        patch.setattr(client.subscriptions, "update", change)
        with pytest.raises(ProviderStateMismatchError):
            await adapter.cancel_deleted_subscription("sub_1", owner, "stop-key")
        assert change.call_count == (0 if malformed_before else 1)


async def test_read_only_report_separates_legacy_and_expired_without_identifiers(
    payment_db: DB,
) -> None:
    old = await _create(payment_db, "stripe")
    await _erase(payment_db, old.user_id)
    async with payment_db.begin() as session:
        await session.execute(delete(DeletionRenewal))
    latest = await _create(payment_db, _STARS)
    await _erase(payment_db, latest.user_id)
    await _create(payment_db, "stripe")
    async with payment_db.begin() as session:
        await session.execute(
            update(DeletionRenewal).values(expires_at=datetime.now(UTC) - timedelta(minutes=1))
        )
    async with payment_db() as session:
        assert await renewal_counts(session) == [
            {
                "provider": "stripe",
                "source": "subscription",
                "state": "untracked",
                "cases": 1,
                "expired_open": 0,
                "expired_recipient": 0,
            },
            {
                "provider": _STARS,
                "source": "subscription",
                "state": "pending",
                "cases": 1,
                "expired_open": 1,
                "expired_recipient": 1,
            },
        ]
        assert await session.scalar(text("SHOW transaction_read_only")) == "on"


async def test_stripe_open_unpaid_checkout_is_retryable() -> None:
    sub = subscription_value({"user_id": str(uuid4())})
    adapter, client = gateway(invoice_value(sub), sub)
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(
            client.checkout.sessions,
            "retrieve",
            Mock(return_value={"status": "open", "payment_status": "unpaid", "subscription": None}),
        )
        with pytest.raises(UnknownProviderOutcomeError):
            await adapter.fetch_subscription_event("checkout.session.completed", "open_test")


@pytest.mark.parametrize("field", ["cancel_at", "items"])
async def test_stripe_scheduled_stop_uses_paid_boundary_instead_of_request_time(field: str) -> None:
    sub = subscription_value({"user_id": str(uuid4())})
    adapter, _ = gateway(invoice_value(sub), sub)
    end = sub.pop("current_period_end")
    sub["canceled_at"] = sub["current_period_start"]
    sub[field] = end if field == "cancel_at" else {"data": [{"current_period_end": end}]}
    fact = await adapter.cancel_subscription("sub_1")
    assert fact.current_period_end and fact.current_period_end.timestamp() == end
