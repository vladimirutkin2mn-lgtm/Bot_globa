"""A READY reading or an assigned arm alone never proves a Telegram delivery."""

from uuid import UUID, uuid4

import pytest

from app.domain import conversion_experiment
from app.domain.conversion_experiment import FreePreviewVariant
from app.providers.numa_product_analytics import ProductFlow, ProductSource
from app.services.numa_delivery_analytics import NumaDeliveryAnalytics
from app.services.numa_product_analytics import NumaProductAnalytics, ProductAttribution
from app.services.numa_reading_funnel import ReadingFunnelCandidate
from app.services.numa_reading_funnel_signal import (
    clear_reading_funnel_signal,
    record_free_answer_delivered,
)
from tests.test_numa_product_analytics_contract import RecordingAnalyticsClient


class FakeDeliveryStore:
    def __init__(self, candidate: ReadingFunnelCandidate | None) -> None:
        self.item = candidate
        self.calls: list[tuple[UUID, UUID]] = []

    async def candidate(self, reading_id: UUID, user_id: UUID) -> ReadingFunnelCandidate | None:
        self.calls.append((reading_id, user_id))
        return self.item


@pytest.mark.parametrize("enabled", [True, False])
async def test_exposure_uses_rendered_variant_and_only_the_matching_ack(
    monkeypatch: pytest.MonkeyPatch, enabled: bool
) -> None:
    monkeypatch.setattr(conversion_experiment, "FREE_PREVIEW_EXPERIMENT_ENABLED", enabled)
    user_id, reading_id = uuid4(), uuid4()
    attribution = ProductAttribution(
        flow=ProductFlow.PERSONAL,
        source=ProductSource.DAILY_HOROSCOPE,
        scenario_version="mystical_psychologist_v1",
        experiment_assignment="free_preview_v1:baseline",
    )
    store = FakeDeliveryStore(ReadingFunnelCandidate(user_id, reading_id, attribution))
    capture = RecordingAnalyticsClient()
    service = NumaDeliveryAnalytics(store, NumaProductAnalytics(capture))
    record_free_answer_delivered(uuid4(), user_id, FreePreviewVariant.BASELINE)
    clear_reading_funnel_signal()
    assert not await service.confirm_current_free_answer()
    assert store.calls == []
    record_free_answer_delivered(reading_id, user_id, FreePreviewVariant.COMPLETE)
    assert await service.confirm_current_free_answer()
    assert not await service.confirm_current_free_answer()
    assert store.calls == [(reading_id, user_id)]
    (delivery,) = capture.events
    subject, event, payload = delivery
    assert subject == str(user_id)
    assert event == "numa_free_answer_delivered"
    assert payload["entity_id"] == str(reading_id)
    assert payload["source"] == "daily_horoscope"
    assert payload["delivery_status"] == "telegram_accepted"
    assert payload["experiment_assignment"] == "free_preview_v1:baseline"
    assert payload.get("preview_variant") == ("complete" if enabled else None)


async def test_failed_lookup_paid_and_unattributed_results_have_no_free_delivery() -> None:
    uid, rid = uuid4(), uuid4()
    attr = ProductAttribution(ProductFlow.PERSONAL, ProductSource.NORMAL_START, "tarot_reader_v1")
    capture = RecordingAnalyticsClient()
    for item in (
        None,
        ReadingFunnelCandidate(uid, rid, None),
        ReadingFunnelCandidate(uid, rid, attr, paid=True),
    ):
        service = NumaDeliveryAnalytics(FakeDeliveryStore(item), NumaProductAnalytics(capture))
        record_free_answer_delivered(rid, uid, FreePreviewVariant.COMPLETE)
        assert not await service.confirm_current_free_answer()
    assert capture.events == []
