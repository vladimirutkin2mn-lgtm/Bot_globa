"""Read access and Telegram acceptance are separate, idempotent transitions."""

import asyncio
from datetime import UTC, datetime
from uuid import uuid4

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.db.analytics import AnalyticsEvent
from app.providers.analytics_postgres import PostgresAnalyticsClient
from app.providers.numa_product_analytics import (
    ProductAnalyticsContractError,
    ProductFlow,
    ProductFunnelEvent,
    ProductSource,
    validate_numa_product_event,
)
from app.services.numa_product_analytics import NumaProductAnalytics, ProductAttribution
from app.services.numa_reading_funnel import (
    NumaReadingFunnelAnalytics,
    SqlAlchemyNumaReadingFunnelStore,
)
from app.services.numa_reading_funnel_signal import (
    ReadingFunnelOutcome,
    clear_reading_funnel_signal,
    record_full_answer_delivered,
    record_reading_funnel_signal,
)
from tests.test_reading_followup_postgres import paid_reading

pytestmark = pytest.mark.postgres
type Sessions = async_sessionmaker[AsyncSession]
DELIVERY = ProductFunnelEvent.FULL_ANSWER_DELIVERED.value
UNLOCK = ProductFunnelEvent.FULL_UNLOCKED.value


async def _events(db: Sessions) -> list[AnalyticsEvent]:
    async with db() as session:
        return list(
            await session.scalars(
                select(AnalyticsEvent).where(AnalyticsEvent.event_name.in_([DELIVERY, UNLOCK]))
            )
        )


@pytest.mark.parametrize("replay", [True, False])
async def test_only_final_ack_counts_even_after_a_partial_failure_or_later_handler_error(
    payment_db: Sessions, replay: bool
) -> None:
    user_id, reading_id = await paid_reading(payment_db)
    analytics = NumaProductAnalytics(PostgresAnalyticsClient(payment_db))
    funnel = NumaReadingFunnelAnalytics(SqlAlchemyNumaReadingFunnelStore(payment_db), analytics)
    await analytics.track(
        user_id=user_id,
        entity_id=reading_id,
        event=ProductFunnelEvent.FREE_ANSWER_READY,
        attribution=ProductAttribution(ProductFlow.PERSONAL, ProductSource.SHARED_DAILY, "test_v1"),
    )
    record_reading_funnel_signal(ReadingFunnelOutcome.FULL_UNLOCKED, reading_id, user_id)
    if replay:
        # Partial delivery has unlocked access but never reached the final ACK.
        assert await funnel.confirm_current_outcome(handler_succeeded=False)
        assert [e.event_name for e in await _events(payment_db)] == [UNLOCK]

    start = datetime.now(UTC)
    record_full_answer_delivered(reading_id, user_id)
    end = datetime.now(UTC)
    # Failure of an unrelated follow-up after the last part does not erase its ACK.
    assert await funnel.confirm_current_outcome(handler_succeeded=False)
    assert not await funnel.confirm_current_outcome(handler_succeeded=True)

    async def reopen() -> None:
        record_full_answer_delivered(reading_id, user_id)
        await funnel.confirm_current_outcome(handler_succeeded=True)

    await asyncio.gather(reopen(), reopen())
    events = await _events(payment_db)
    assert sorted(e.event_name for e in events) == sorted([UNLOCK, DELIVERY])
    delivered = next(e for e in events if e.event_name == DELIVERY)
    assert delivered.subject_id == str(user_id)
    assert delivered.idempotency_key == f"{DELIVERY}:{reading_id}"
    props = delivered.properties
    assert props["entity_id"] == str(reading_id)
    assert props["delivery_status"] == "telegram_accepted"
    assert props["source"] == ProductSource.SHARED_DAILY.value
    assert props["test_traffic"] == "false"
    assert start <= datetime.fromisoformat(props["accepted_at"]) <= end
    for extra in (
        {"question": "private-text"},
        {"telegram_user_id": "1"},
        {"delivery_status": "pending"},
        {"accepted_at": "not-a-timestamp"},
        {"accepted_at": "2026-01-01T00:00:00"},
        {"accepted_at": "2026-01-02T00:00:00.000000+02:00"},
    ):
        with pytest.raises(ProductAnalyticsContractError) as caught:
            validate_numa_product_event(DELIVERY, {**props, **extra})
        assert "private-text" not in str(caught.value)


async def test_history_without_prior_analytics_keeps_test_marker_and_creates_no_unlock(
    payment_db: Sessions,
) -> None:
    uid, rid = await paid_reading(payment_db)
    client = PostgresAnalyticsClient(payment_db, test_user_ids=frozenset({str(uid)}))
    funnel = NumaReadingFunnelAnalytics(
        SqlAlchemyNumaReadingFunnelStore(payment_db), NumaProductAnalytics(client)
    )
    record_full_answer_delivered(rid, uid)
    assert await funnel.confirm_current_outcome(handler_succeeded=True)
    (event,) = await _events(payment_db)
    assert event.event_name == DELIVERY
    assert event.properties["source"] == "unattributed"
    assert event.properties["test_traffic"] == "true"
    assert event.properties["experiment_assignment"] == "unknown"


async def test_old_preview_keeps_its_own_test_attribution(payment_db: Sessions) -> None:
    uid, rid = await paid_reading(payment_db)
    analytics = NumaProductAnalytics(PostgresAnalyticsClient(payment_db))
    funnel = NumaReadingFunnelAnalytics(SqlAlchemyNumaReadingFunnelStore(payment_db), analytics)
    for i in range(52):
        await analytics.track(
            user_id=uid,
            entity_id=rid if i == 0 else uuid4(),
            event=ProductFunnelEvent.FREE_ANSWER_READY,
            attribution=ProductAttribution(
                ProductFlow.PERSONAL,
                ProductSource.TEST_CAMPAIGN if i == 0 else ProductSource.NORMAL_START,
                "test_v1",
            ),
        )
    record_full_answer_delivered(rid, uid)
    await funnel.confirm_current_outcome(handler_succeeded=True)
    (event,) = await _events(payment_db)
    assert event.properties["source"] == "test_campaign"
    assert event.properties["test_traffic"] == "true"


async def test_do_not_count_wrong_owner_preview_or_stale_ack(payment_db: Sessions) -> None:
    uid, rid = await paid_reading(payment_db)
    preview_uid, preview_rid = await paid_reading(
        payment_db, status="preview_ready", access="preview"
    )
    funnel = NumaReadingFunnelAnalytics(
        SqlAlchemyNumaReadingFunnelStore(payment_db),
        NumaProductAnalytics(PostgresAnalyticsClient(payment_db)),
    )
    record_full_answer_delivered(rid, uid)
    clear_reading_funnel_signal()
    assert not await funnel.confirm_current_outcome(handler_succeeded=True)
    for reading_id, user_id in [(rid, uuid4()), (preview_rid, preview_uid)]:
        record_full_answer_delivered(reading_id, user_id)
        assert not await funnel.confirm_current_outcome(handler_succeeded=True)
    record_reading_funnel_signal(ReadingFunnelOutcome.PAYWALL_REQUIRED, rid, uid)
    record_full_answer_delivered(rid, uid)
    await funnel.confirm_current_outcome(handler_succeeded=True)
    assert await _events(payment_db) == []


async def test_first_ack_wins_even_if_saved_late_without_erasing_a_test_marker(
    payment_db: Sessions,
) -> None:
    uid, rid = await paid_reading(payment_db)
    analytics = NumaProductAnalytics(PostgresAnalyticsClient(payment_db))
    funnel = NumaReadingFunnelAnalytics(SqlAlchemyNumaReadingFunnelStore(payment_db), analytics)
    record_full_answer_delivered(rid, uid)
    await funnel.confirm_current_outcome(handler_succeeded=True)
    (first,) = await _events(payment_db)
    later = "2099-01-01T08:00:00.000000+00:00"
    earlier = "2020-01-01T08:00:00.000000+00:00"
    client = PostgresAnalyticsClient(payment_db)
    await client.track(
        str(uid), DELIVERY, {**first.properties, "accepted_at": later, "test_traffic": "true"}
    )
    (intermediate,) = await _events(payment_db)
    assert intermediate.properties["accepted_at"] == first.properties["accepted_at"]
    assert intermediate.properties["test_traffic"] == "true"
    await client.track(str(uid), DELIVERY, {**first.properties, "accepted_at": earlier})
    await client.track(
        str(uuid4()),
        DELIVERY,
        {**first.properties, "accepted_at": "2019-01-01T08:00:00.000000+00:00"},
    )
    (final,) = await _events(payment_db)
    assert final.id == first.id and final.subject_id == str(uid)
    assert final.properties == {**first.properties, "accepted_at": earlier, "test_traffic": "true"}
