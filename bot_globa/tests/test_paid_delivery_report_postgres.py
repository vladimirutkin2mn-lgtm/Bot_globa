"""The five-minute denominator is the ledger, independent of preview and unlock telemetry."""

from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.db.analytics import AnalyticsEvent
from app.db.models import CreditTransaction, PaymentOrder
from app.services.numa_paid_delivery_report import paid_delivery_report
from tests.test_reading_followup_postgres import paid_reading

pytestmark = pytest.mark.postgres
type Sessions = async_sessionmaker[AsyncSession]
NOW = datetime(2026, 12, 29, 10, tzinfo=UTC)
START = NOW - timedelta(hours=1)
END = NOW - timedelta(minutes=1)


async def _debit(db: Sessions, at: datetime) -> tuple[UUID, UUID]:
    uid, rid = await paid_reading(db)
    async with db.begin() as session:
        spend = (await session.scalars(select(CreditTransaction).filter_by(reading_id=rid))).one()
        spend.created_at = at
    return uid, rid


def _event(uid: UUID, rid: UUID, at: datetime, *, test: bool = False) -> AnalyticsEvent:
    return AnalyticsEvent(
        subject_id=str(uid),
        event_name="numa_full_answer_delivered",
        idempotency_key=str(uuid4()),
        created_at=at,
        properties={
            "delivery_status": "telegram_accepted",
            "entity_id": str(rid),
            "accepted_at": at.isoformat(timespec="microseconds"),
            "test_traffic": "true" if test else "false",
        },
    )


async def test_first_charge_window_late_receipts_pending_and_test_traffic(
    payment_db: Sessions,
) -> None:
    on_time = await _debit(payment_db, START)
    edge = await _debit(payment_db, NOW - timedelta(minutes=5))
    slow = await _debit(payment_db, START)
    missing = await _debit(payment_db, START)
    pending = await _debit(payment_db, END - timedelta(seconds=1))
    await _debit(payment_db, END)
    await _debit(payment_db, START - timedelta(seconds=1))
    configured = await _debit(payment_db, START)
    marked = await _debit(payment_db, START)
    async with payment_db.begin() as session:
        session.add_all(
            [
                _event(*on_time, START + timedelta(minutes=2)),
                _event(*on_time, START + timedelta(minutes=6)),
                _event(*edge, NOW),
                _event(*slow, START + timedelta(minutes=5, microseconds=1)),
                _event(slow[0], missing[1], START),
                _event(*missing, START - timedelta(seconds=1)),
                _event(*pending, END),
                _event(*marked, START, test=True),
            ]
        )
        debit = (
            await session.scalars(select(CreditTransaction).filter_by(reading_id=missing[1]))
        ).one()
        session.add(
            CreditTransaction(
                user_id=missing[0],
                type="refund",
                amount=1,
                idempotency_key="refund",
                reverses_transaction_id=debit.id,
                created_at=END,
            )
        )
    async with payment_db() as session:
        row = await paid_delivery_report(
            session,
            start_at=START,
            end_at=END,
            as_of=NOW,
            test_users=frozenset({str(configured[0])}),
        )
    assert row.readings_charged == 5
    assert row.pending == 1 and row.spends_refunded == 1
    assert (row.within_5m, row.late, row.unconfirmed) == (2, 1, 1)
    assert row.delivery_rate_5m == 0.5
    assert row.completed_orders == 0


async def test_orders_are_reconciled_independently_of_delivery(payment_db: Sessions) -> None:
    async with payment_db.begin() as session:
        for i, amount in enumerate([5, 1, 0, 5]):
            uid, _ = await _debit(payment_db, END)
            order = PaymentOrder(
                user_id=uid,
                provider="stripe",
                product_code="pack",
                status="completed",
                credits=5,
                amount_minor=100,
                currency="USD",
                completed_at=START,
                created_at=START,
                provider_payment_id=str(uuid4()),
                provider_live_mode=i != 3,
            )
            session.add(order)
            await session.flush()
            if amount:
                session.add(
                    CreditTransaction(
                        user_id=uid,
                        type="purchase",
                        amount=amount,
                        product_code=order.product_code,
                        payment_order_id=order.id,
                        idempotency_key=str(uuid4()),
                        created_at=END,
                    )
                )
    async with payment_db() as session:
        row = await paid_delivery_report(
            session,
            start_at=START,
            end_at=END,
            as_of=NOW,
            test_users=frozenset(),
        )
        assert (row.completed_orders, row.credited_orders, row.orders_with_credit_discrepancy) == (
            3,
            2,
            2,
        )
        assert row.readings_charged == 0 and row.delivery_rate_5m is None
        with pytest.raises(ValueError):
            await paid_delivery_report(
                session,
                start_at=END,
                end_at=NOW,
                as_of=END,
                test_users=frozenset(),
            )


async def test_test_source_future_marker_and_bad_receipt_are_handled(payment_db: Sessions) -> None:
    synthetic = await _debit(payment_db, START)
    real = await _debit(payment_db, START)
    test_source = _event(*synthetic, START)
    test_source.properties["source"] = "test_campaign"
    bad = _event(*real, START)
    bad.properties["accepted_at"] = "2026-13-32T10:11:12.345678+00:00"
    async with payment_db.begin() as session:
        session.add_all([test_source, bad, _event(*real, NOW + timedelta(minutes=1), test=True)])
    async with payment_db() as session:
        row = await paid_delivery_report(
            session, start_at=START, end_at=END, as_of=NOW, test_users=frozenset()
        )
    assert row.readings_charged == row.unconfirmed == 1
    assert row.delivery_rate_5m == 0
