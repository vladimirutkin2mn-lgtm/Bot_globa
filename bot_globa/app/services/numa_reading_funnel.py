"""Privacy-safe analytics for paywall, full access and Telegram acceptance."""

import logging
from dataclasses import dataclass
from typing import Protocol
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.db.analytics import AnalyticsEvent
from app.db.models import User
from app.db.reading_models import Persona, Reading
from app.domain.conversion_experiment import FREE_PREVIEW_EXPERIMENT, FREE_PREVIEW_SCENARIOS
from app.domain.products import ProductCode
from app.domain.reading import ReadingStatus
from app.providers.numa_product_analytics import (
    ProductFlow,
    ProductFunnelEvent,
    ProductSource,
    UnlockKind,
    validate_numa_product_event,
)
from app.services.numa_product_analytics import NumaProductAnalytics, ProductAttribution
from app.services.numa_reading_funnel_signal import (
    ReadingFunnelOutcome,
    consume_reading_funnel_signal,
)

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class ReadingFunnelCandidate:
    user_id: UUID
    reading_id: UUID
    attribution: ProductAttribution | None
    paid: bool = False


class NumaReadingFunnelStore(Protocol):
    async def candidate(
        self,
        reading_id: UUID,
        user_id: UUID,
    ) -> ReadingFunnelCandidate | None: ...


class SqlAlchemyNumaReadingFunnelStore:
    """Recover funnel attribution without reading sensitive content."""

    def __init__(self, sessions: async_sessionmaker[AsyncSession]) -> None:
        self._sessions = sessions

    async def candidate(
        self,
        reading_id: UUID,
        user_id: UUID,
    ) -> ReadingFunnelCandidate | None:
        async with self._sessions() as session:
            reading = (
                await session.execute(
                    select(Reading.status, Persona.code)
                    .join_from(Reading, Persona, Persona.id == Reading.persona_id)
                    .join(User, User.id == Reading.user_id)
                    .where(
                        Reading.id == reading_id,
                        Reading.user_id == user_id,
                        User.privacy_status == "active",
                    )
                )
            ).one_or_none()
            if reading is None:
                return None
            status, persona = reading
            if status not in (ReadingStatus.PREVIEW_READY.value, ReadingStatus.FULL_READY.value):
                return None

            # FULL_READY requires positive cost, full access and a spend transaction.
            paid = status == ReadingStatus.FULL_READY.value
            name = ProductFunnelEvent.FREE_ANSWER_READY.value
            event = await session.scalar(
                select(AnalyticsEvent).where(
                    AnalyticsEvent.idempotency_key == f"{name}:{reading_id}",
                    AnalyticsEvent.event_name == name,
                    AnalyticsEvent.subject_id == str(user_id),
                )
            )
            if event is None:
                return ReadingFunnelCandidate(user_id, reading_id, None, paid)
            try:
                validate_numa_product_event(name, event.properties)
                if (
                    event.properties["entity_id"] != str(reading_id)
                    or event.properties["flow"] != ProductFlow.PERSONAL.value
                ):
                    return None
                # Older READY rows could carry the previous menu choice, even for Astro.
                scenario = f"{persona}_v1"
                assignment = event.properties["experiment_assignment"]
                if scenario not in FREE_PREVIEW_SCENARIOS and assignment.startswith(
                    f"{FREE_PREVIEW_EXPERIMENT}:"
                ):
                    assignment = "control"
                attribution = ProductAttribution(
                    flow=ProductFlow.PERSONAL,
                    source=ProductSource(event.properties["source"]),
                    scenario_version=scenario,
                    experiment_assignment=assignment,
                    conversion_hook=event.properties["conversion_hook"],
                    test_traffic=event.properties["test_traffic"] == "true"
                    or event.properties["source"] == ProductSource.TEST_CAMPAIGN.value,
                    calculation_timezone=event.properties["calculation_timezone"],
                )
            except (KeyError, ValueError):
                return None
            return ReadingFunnelCandidate(user_id, reading_id, attribution, paid)


class NumaReadingFunnelAnalytics:
    """Track access independently of acceptance, including a replay from history."""

    def __init__(
        self,
        store: NumaReadingFunnelStore,
        analytics: NumaProductAnalytics,
    ) -> None:
        self._store = store
        self._analytics = analytics

    async def confirm_current_outcome(self, *, handler_succeeded: bool) -> bool:
        signal = consume_reading_funnel_signal()
        if signal is None:
            return False
        if signal.outcome is ReadingFunnelOutcome.PAYWALL_REQUIRED and not handler_succeeded:
            return False

        candidate = await self._store.candidate(signal.reading_id, signal.user_id)
        if candidate is None:
            return False

        delivered = False
        if signal.accepted_at is not None and candidate.paid:
            # A later screen can fail after the complete answer was already accepted.
            try:
                await self._analytics.track(
                    user_id=candidate.user_id,
                    entity_id=candidate.reading_id,
                    event=ProductFunnelEvent.FULL_ANSWER_DELIVERED,
                    attribution=candidate.attribution
                    or ProductAttribution(
                        flow=ProductFlow.PERSONAL,
                        source=ProductSource.UNATTRIBUTED,
                        scenario_version="unknown",
                        experiment_assignment="unknown",
                        conversion_hook="unknown",
                        calculation_timezone="UTC",
                    ),
                    properties={
                        "delivery_status": "telegram_accepted",
                        "accepted_at": signal.accepted_at.isoformat(timespec="microseconds"),
                    },
                )
                delivered = True
            except Exception:
                logger.warning("numa_full_delivery_analytics_failed")
        if signal.outcome is ReadingFunnelOutcome.FULL_REOPENED or candidate.attribution is None:
            return delivered

        if signal.outcome is ReadingFunnelOutcome.PAYWALL_REQUIRED:
            event = ProductFunnelEvent.PAYWALL_SHOWN
            properties = None
        else:
            event = ProductFunnelEvent.FULL_UNLOCKED
            properties = {
                "unlock_kind": UnlockKind.EXISTING_CREDIT,
                "product_code": ProductCode.READING_SINGLE,
            }
        await self._analytics.track(
            user_id=candidate.user_id,
            entity_id=candidate.reading_id,
            event=event,
            attribution=candidate.attribution,
            properties=properties,
        )
        return True
