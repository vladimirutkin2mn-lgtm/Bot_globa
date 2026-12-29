"""Read-only reconciliation of paid orders and full reading delivery. No user-level output."""

import argparse
import asyncio
import json
from dataclasses import asdict
from datetime import UTC, datetime

from sqlalchemy.exc import SQLAlchemyError

from app.config import get_settings
from app.db.session import create_engine, create_session_factory
from app.observability.settings import get_observability_settings
from app.services.numa_paid_delivery_report import paid_delivery_report


async def _run(start: datetime, end: datetime | None) -> None:
    settings = get_observability_settings()
    if settings.analytics_backend != "postgres":
        raise SystemExit("Delivery measurement requires PostgreSQL analytics.")
    observed = datetime.now(UTC)
    end = end or observed
    engine = create_engine(str(get_settings().database_url))
    try:
        async with create_session_factory(engine)() as session:
            report = await paid_delivery_report(
                session,
                start_at=start,
                end_at=end,
                as_of=observed,
                test_users=settings.analytics_test_users,
            )
        print(
            json.dumps(
                {
                    "start": start.isoformat(),
                    "end": end.isoformat(),
                    "as_of": observed.isoformat(),
                    **asdict(report),
                },
                indent=2,
            )
        )
    finally:
        await engine.dispose()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--start",
        type=datetime.fromisoformat,
        required=True,
        help="Inclusive ISO time with timezone, after instrumentation went live",
    )
    parser.add_argument(
        "--end", type=datetime.fromisoformat, help="Exclusive ISO time with timezone"
    )
    args = parser.parse_args()
    try:
        asyncio.run(_run(args.start, args.end))
    except (SQLAlchemyError, OSError, ValueError):
        parser.error("Check report dates, analytics settings and database availability.")
