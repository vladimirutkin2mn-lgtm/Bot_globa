"""Aggregate the purchase ledger and the independent paid-reading delivery cohort."""

from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

# A credit pack may fund many readings, possibly much later. Never join orders to
# individual readings by user or infer delivery from a successful charge.
_REPORT = text(
    """
    WITH excluded AS (
        SELECT unnest(CAST(:test_users AS text[])) AS subject
        UNION
        SELECT subject_id FROM analytics_events
        WHERE event_name LIKE 'numa_%' AND created_at <= :as_of
          AND (properties ->> 'test_traffic' = 'true' OR properties ->> 'source' = 'test_campaign')
        UNION
        SELECT user_id::text FROM payment_orders
        WHERE provider_live_mode IS FALSE AND created_at <= :as_of
    ), orders AS (
        SELECT count(*) AS completed_orders,
               count(c.id) AS credited_orders,
               count(*) FILTER (WHERE c.id IS NULL OR c.amount <> o.credits)
                   AS orders_with_credit_discrepancy
        FROM payment_orders o
        LEFT JOIN credit_transactions c
          ON c.payment_order_id = o.id AND c.user_id = o.user_id
         AND c.type = 'purchase' AND c.created_at <= :as_of
        WHERE o.status = 'completed' AND o.completed_at >= :start_at AND o.completed_at < :end_at
          AND NOT EXISTS (SELECT 1 FROM excluded WHERE subject = o.user_id::text)
    ), first_spend AS (
        SELECT DISTINCT ON (reading_id) id, reading_id, user_id, created_at AS spent_at
        FROM credit_transactions
        WHERE type = 'spend' AND reading_id IS NOT NULL AND created_at < :end_at
        ORDER BY reading_id, created_at, id
    ), cohort AS (
        SELECT s.*, s.spent_at + interval '5 minutes' AS deadline,
               EXISTS (SELECT 1 FROM credit_transactions r
                       WHERE r.reverses_transaction_id = s.id AND r.type = 'refund'
                         AND r.created_at <= :as_of) AS refunded
        FROM first_spend s
        WHERE s.spent_at >= :start_at
          AND NOT EXISTS (SELECT 1 FROM excluded WHERE subject = s.user_id::text)
    ), receipts AS (
        SELECT e.subject_id, e.properties ->> 'entity_id' AS reading,
               CASE WHEN e.properties ->> 'accepted_at' LIKE '____-__-__T__:__:__.______+00:00'
                         AND pg_input_is_valid(e.properties ->> 'accepted_at', 'timestamptz')
                    THEN CAST(e.properties ->> 'accepted_at' AS timestamptz)
               END AS accepted
        FROM analytics_events e
        WHERE e.event_name = 'numa_full_answer_delivered'
          AND e.properties ->> 'delivery_status' = 'telegram_accepted'
          AND e.properties ->> 'test_traffic' = 'false'
          AND e.created_at <= :as_of
    ), observed AS (
        SELECT c.reading_id, c.deadline, c.refunded, min(r.accepted) AS accepted
        FROM cohort c
        LEFT JOIN receipts r
          ON r.subject_id = c.user_id::text AND r.reading = c.reading_id::text
         AND r.accepted BETWEEN c.spent_at AND :as_of
        GROUP BY c.reading_id, c.deadline, c.refunded
    ), deliveries AS (
        SELECT count(*) AS readings_charged,
               count(*) FILTER (WHERE refunded) AS spends_refunded,
               count(*) FILTER (WHERE deadline > :as_of) AS pending,
               count(*) FILTER (WHERE deadline <= :as_of AND accepted <= deadline) AS within_5m,
               count(*) FILTER (WHERE deadline <= :as_of AND accepted > deadline) AS late,
               count(*) FILTER (WHERE deadline <= :as_of AND accepted IS NULL) AS unconfirmed
        FROM observed
    )
    SELECT * FROM orders CROSS JOIN deliveries
    """
)


@dataclass(frozen=True, slots=True)
class PaidDeliveryReport:
    completed_orders: int
    credited_orders: int
    orders_with_credit_discrepancy: int
    readings_charged: int
    spends_refunded: int
    pending: int
    within_5m: int
    late: int
    unconfirmed: int
    delivery_rate_5m: float | None


async def paid_delivery_report(
    session: AsyncSession,
    *,
    start_at: datetime,
    end_at: datetime,
    as_of: datetime,
    test_users: frozenset[str],
) -> PaidDeliveryReport:
    """Report on first debits in [start_at, end_at), including later confirmations."""
    if any(t.utcoffset() is None for t in (start_at, end_at, as_of)):
        raise ValueError("report times must include a time zone")
    if not start_at < end_at <= as_of:
        raise ValueError("expected start < end <= observation time")
    result = await session.execute(
        _REPORT,
        {"start_at": start_at, "end_at": end_at, "as_of": as_of, "test_users": sorted(test_users)},
    )
    counts = result.mappings().one()
    mature = counts["readings_charged"] - counts["pending"]
    return PaidDeliveryReport(
        **counts, delivery_rate_5m=counts["within_5m"] / mature if mature else None
    )
