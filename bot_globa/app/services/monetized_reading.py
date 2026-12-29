"""Financial orchestration for unlocking an already generated oracle reading."""

import asyncio
from dataclasses import dataclass
from enum import StrEnum
from typing import Protocol
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.db.reading_models import Reading
from app.domain.horoscope import AstrologyReadingResult
from app.domain.reading import ReadingAccess, ReadingStatus
from app.domain.reading_result import ReadingResult
from app.repositories.readings import FullAccessPromotion
from app.services.credits_service import CreditsService, RefundOutcome, SpendOutcome
from app.services.numa_reading_funnel_signal import (
    ReadingFunnelOutcome,
    clear_reading_funnel_signal,
    record_reading_funnel_signal,
)
from app.services.stored_reading_result import owned_reading_query, validate_stored_reading


class PaidReadingStore(Protocol):
    async def load_result(self, reading_id: UUID, user_id: UUID) -> dict[str, object] | None: ...

    async def promote_full_access_with_status(
        self,
        reading_id: UUID,
        user_id: UUID,
        cost_units: int,
        transaction_id: UUID,
    ) -> FullAccessPromotion: ...


class MonetizedReadingStatus(StrEnum):
    FULL_COMPLETED = "full_completed"
    INSUFFICIENT_CREDITS = "insufficient_credits"
    CONFIRMATION_REQUIRED = "confirmation_required"
    NOT_FOUND = "not_found"
    DELETED = "deleted"
    NOT_READY = "not_ready"
    CORRUPTED_RESULT = "corrupted_result"
    TECHNICAL_FAILURE_REFUNDED = "technical_failure_refunded"
    TECHNICAL_FAILURE_ALREADY_REFUNDED = "technical_failure_already_refunded"
    TECHNICAL_FAILURE_REFUND_FAILED = "technical_failure_refund_failed"


@dataclass(frozen=True, slots=True)
class MonetizedReadingResult:
    status: MonetizedReadingStatus
    result: ReadingResult | AstrologyReadingResult | None = None
    balance: int | None = None
    newly_unlocked: bool = False
    retry_after_refund: UUID | None = None


class MonetizedReadingService:
    """Charge once, grant once and refund unless durable full access was granted."""

    def __init__(
        self,
        sessions: async_sessionmaker[AsyncSession],
        credits: CreditsService,
        readings: PaidReadingStore,
        price_credits: int,
        *,
        expected_schema: str | None = None,
    ) -> None:
        if price_credits < 1:
            raise ValueError("reading price must be positive")
        self._sessions = sessions
        self._credits = credits
        self._readings = readings
        self._price = price_credits
        self._expected_schema = expected_schema

    @property
    def price_credits(self) -> int:
        return self._price

    async def unlock_full(
        self,
        reading_id: UUID,
        user_id: UUID,
        *,
        retry_after_refund: UUID | None = None,
        allow_new_spend: bool = True,
    ) -> MonetizedReadingResult:
        clear_reading_funnel_signal()
        state = await self._state(reading_id, user_id)
        if state is None:
            return MonetizedReadingResult(MonetizedReadingStatus.NOT_FOUND)
        if state.status == ReadingStatus.DELETED.value:
            return MonetizedReadingResult(MonetizedReadingStatus.DELETED)
        if state.status not in {
            ReadingStatus.PREVIEW_READY.value,
            ReadingStatus.FULL_READY.value,
        }:
            return MonetizedReadingResult(MonetizedReadingStatus.NOT_READY)

        result = await self._validated_result(state)
        if result is None:
            return MonetizedReadingResult(MonetizedReadingStatus.CORRUPTED_RESULT)
        if state.access_level == ReadingAccess.FULL.value:
            return MonetizedReadingResult(MonetizedReadingStatus.FULL_COMPLETED, result)

        if not allow_new_spend:
            spent = await self._credits.spend_reading(
                user_id, reading_id, self._price, allow_new_spend=False
            )
        elif retry_after_refund is None:
            spent = await self._credits.spend_reading(user_id, reading_id, self._price)
        else:
            spent = await self._credits.spend_reading(
                user_id, reading_id, self._price, retry_after_refund=retry_after_refund
            )
        if spent.outcome is SpendOutcome.CONFIRMATION_REQUIRED:
            return MonetizedReadingResult(MonetizedReadingStatus.CONFIRMATION_REQUIRED)
        if spent.outcome is SpendOutcome.ALREADY_SPENT_REFUNDED:
            return MonetizedReadingResult(
                MonetizedReadingStatus.TECHNICAL_FAILURE_ALREADY_REFUNDED,
                retry_after_refund=spent.refunded_spend_id,
            )
        if spent.outcome is SpendOutcome.INSUFFICIENT_BALANCE:
            record_reading_funnel_signal(
                ReadingFunnelOutcome.PAYWALL_REQUIRED,
                reading_id,
                user_id,
            )
            return MonetizedReadingResult(
                MonetizedReadingStatus.INSUFFICIENT_CREDITS,
                balance=spent.balance,
            )
        if spent.transaction_id is None or spent.outcome not in {
            SpendOutcome.SPENT,
            SpendOutcome.ALREADY_SPENT_ACTIVE,
        }:
            return MonetizedReadingResult(MonetizedReadingStatus.NOT_FOUND)

        # The price can change while a committed debit awaits promotion.
        cost = spent.debited_units if spent.debited_units is not None else self._price
        try:
            promotion = await self._readings.promote_full_access_with_status(
                reading_id,
                user_id,
                cost,
                spent.transaction_id,
            )
        except asyncio.CancelledError:
            try:
                await self._credits.refund_reading_if_not_full(
                    user_id,
                    reading_id,
                    spent.transaction_id,
                    cost,
                )
            finally:
                raise
        except Exception:
            return await self._refund_result(state, spent.transaction_id, cost)
        if not promotion.newly_unlocked:
            return MonetizedReadingResult(MonetizedReadingStatus.FULL_COMPLETED, result)
        record_reading_funnel_signal(
            ReadingFunnelOutcome.FULL_UNLOCKED,
            reading_id,
            user_id,
        )
        return MonetizedReadingResult(
            MonetizedReadingStatus.FULL_COMPLETED,
            result,
            newly_unlocked=True,
        )

    async def _state(self, reading_id: UUID, user_id: UUID) -> Reading | None:
        async with self._sessions() as session:
            reading: Reading | None = await session.scalar(owned_reading_query(reading_id, user_id))
            return reading

    async def _validated_result(
        self,
        state: Reading,
    ) -> ReadingResult | AstrologyReadingResult | None:
        if self._expected_schema is not None and state.schema_version != self._expected_schema:
            return None
        try:
            payload = await self._readings.load_result(state.id, state.user_id)
            return validate_stored_reading(
                payload, schema_version=state.schema_version, topic=state.topic
            )
        except (ValueError, TypeError):
            return None

    async def _refund_result(
        self,
        state: Reading,
        spend_id: UUID,
        cost: int,
    ) -> MonetizedReadingResult:
        refund = await self._credits.refund_reading_if_not_full(
            state.user_id,
            state.id,
            spend_id,
            cost,
        )
        if refund is RefundOutcome.ACCESS_ALREADY_GRANTED:
            result = await self._validated_result(state)
            if result is None:
                return MonetizedReadingResult(MonetizedReadingStatus.CORRUPTED_RESULT)
            return MonetizedReadingResult(MonetizedReadingStatus.FULL_COMPLETED, result)
        if refund is RefundOutcome.REFUNDED:
            status = MonetizedReadingStatus.TECHNICAL_FAILURE_REFUNDED
        elif refund is RefundOutcome.ALREADY_REFUNDED:
            status = MonetizedReadingStatus.TECHNICAL_FAILURE_ALREADY_REFUNDED
        else:
            return MonetizedReadingResult(MonetizedReadingStatus.TECHNICAL_FAILURE_REFUND_FAILED)
        return MonetizedReadingResult(status, retry_after_refund=spend_id)
