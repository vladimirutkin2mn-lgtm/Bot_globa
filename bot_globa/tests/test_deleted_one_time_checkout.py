"""A late one-time checkout must not be displayed after deletion or replacement."""

import asyncio
from uuid import uuid4

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.config import Settings
from app.db.models import BillingJob, BillingOutboxEvent, CreditTransaction, PaymentOrder
from app.domain.billing import BillingCatalog
from app.providers.analytics import NoOpAnalyticsClient
from app.providers.payments.base import (
    PaymentProviderName,
    PermanentProviderError,
    UnknownProviderOutcomeError,
)
from app.providers.payments.gateway import CreateCheckout, HostedCheckout
from app.services.checkout_service import CheckoutRejectedError, CheckoutService
from app.services.data_deletion import DataDeletionOutcome, DataDeletionService
from tests.test_checkout_service_postgres import IdempotentGateway, _settings, _user

pytestmark = pytest.mark.postgres


@pytest.mark.parametrize("outcome", ["success", "timeout", "rejection"])
@pytest.mark.parametrize("deleted", [True, False])
async def test_late_one_time_checkout_is_rejected(
    payment_db: async_sessionmaker[AsyncSession], settings: Settings, outcome: str, deleted: bool
) -> None:
    user = await _user(payment_db)
    config = _settings(settings)
    replacement = uuid4()

    class LateGateway(IdempotentGateway):
        async def create_checkout(self, request: CreateCheckout) -> HostedCheckout:
            async with asyncio.timeout(10), payment_db.begin() as session:
                if deleted:
                    deletion = DataDeletionService(session, NoOpAnalyticsClient())
                    assert await deletion.delete_account(user.id) is DataDeletionOutcome.DELETED
                else:
                    order = (await session.scalars(select(PaymentOrder))).one()
                    order.checkout_creation_attempt_id = replacement
            if outcome == "timeout":
                raise UnknownProviderOutcomeError
            if outcome == "rejection":
                raise PermanentProviderError
            return await super().create_checkout(request)

    service = CheckoutService(
        payment_db, config, BillingCatalog(config), {PaymentProviderName.YOOKASSA: LateGateway()}
    )
    with pytest.raises(CheckoutRejectedError):
        await service.create_one_time_checkout(
            user.id, "reading_single", "RU", "RUB", receipt_contact="buyer@example.com"
        )
    async with payment_db() as session:
        order = (await session.scalars(select(PaymentOrder))).one()
        assert order.checkout_url is None and order.provider_checkout_id is None
        if deleted:
            assert order.status == "cancelled" and order.failure_code == "user_deleted"
            assert order.encrypted_receipt_contact is None
        else:
            assert order.status == "creating" and order.checkout_creation_attempt_id == replacement
            assert order.encrypted_receipt_contact is not None
        assert await session.scalar(select(BillingJob)) is None
        assert await session.scalar(select(BillingOutboxEvent)) is None
        assert await session.scalar(select(CreditTransaction)) is None
