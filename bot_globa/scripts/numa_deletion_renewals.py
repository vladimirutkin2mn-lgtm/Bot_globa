"""Read-only counts of subscription stops and unresolved initial orders after deletion."""

import asyncio
import json

from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.db.session import create_engine, create_session_factory

_COUNTS = text("""
    WITH sources AS (
        SELECT s.provider, 'subscription' AS source, r.state, r.expires_at,
               r.recipient IS NOT NULL AS routed
        FROM subscriptions s
        JOIN users u ON u.id = s.user_id AND u.privacy_status = 'deleted'
        LEFT JOIN deletion_renewals r ON r.subscription_id = s.id
        WHERE s.provider <> 'yookassa' OR r.id IS NOT NULL
        UNION ALL
        SELECT o.provider, 'initial_order', r.state, r.expires_at, false
        FROM payment_orders o
        JOIN users u ON u.id = o.user_id AND u.privacy_status = 'deleted'
        LEFT JOIN deletion_renewals r ON r.order_id = o.id
        WHERE o.mode = 'subscription_initial'
          AND (r.id IS NOT NULL OR o.failure_code = 'user_deleted'
               OR o.status IN ('creating', 'pending', 'manual_review'))
    )
    SELECT CASE WHEN provider IN ('stripe', 'telegram_stars', 'yookassa')
                THEN provider ELSE 'other' END AS provider,
           source, COALESCE(state, 'untracked') AS state, count(*) AS cases,
           count(*) FILTER (WHERE state IN ('pending', 'processing')
                            AND expires_at <= now()) AS expired_open,
           count(*) FILTER (WHERE routed AND expires_at <= now()) AS expired_recipient
    FROM sources
    GROUP BY 1, 2, 3 ORDER BY 1, 2, 3
""")


async def renewal_counts(session: AsyncSession) -> list[dict[str, object]]:
    await session.execute(text("SET TRANSACTION READ ONLY"))
    await session.execute(text("SET LOCAL lock_timeout = '1s'"))
    await session.execute(text("SET LOCAL statement_timeout = '10s'"))
    rows = await session.execute(_COUNTS)
    return [dict(row) for row in rows.mappings()]


async def _run() -> None:
    engine = create_engine(str(get_settings().database_url))
    try:
        async with create_session_factory(engine)() as session:
            print(json.dumps(await renewal_counts(session), indent=2))
    finally:
        await engine.dispose()


if __name__ == "__main__":
    try:
        asyncio.run(_run())
    except (SQLAlchemyError, OSError, ValueError):
        raise SystemExit("Check database access and migration 42.") from None
