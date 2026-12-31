"""Confirm substantive free answers from the renderer's final Telegram ACK."""

from app.domain import conversion_experiment
from app.providers.numa_product_analytics import ProductFunnelEvent
from app.services.numa_product_analytics import NumaProductAnalytics
from app.services.numa_reading_funnel import NumaReadingFunnelStore
from app.services.numa_reading_funnel_signal import consume_free_answer_signal


class NumaDeliveryAnalytics:
    """Readiness, assignment and actual preview delivery are independent facts."""

    def __init__(self, store: NumaReadingFunnelStore, analytics: NumaProductAnalytics) -> None:
        self._store = store
        self._analytics = analytics

    async def confirm_current_free_answer(self) -> bool:
        signal = consume_free_answer_signal()
        if signal is None:
            return False
        candidate = await self._store.candidate(signal.reading_id, signal.user_id)
        if candidate is None or candidate.paid or candidate.attribution is None:
            return False

        attribution = candidate.attribution
        variant = None
        if (
            conversion_experiment.FREE_PREVIEW_EXPERIMENT_ENABLED
            and attribution.scenario_version in conversion_experiment.FREE_PREVIEW_SCENARIOS
        ):
            variant = signal.variant
        await self._analytics.track(
            user_id=candidate.user_id,
            entity_id=candidate.reading_id,
            event=ProductFunnelEvent.FREE_ANSWER_DELIVERED,
            attribution=attribution,
            properties={"delivery_status": "telegram_accepted", "preview_variant": variant},
        )
        return True
