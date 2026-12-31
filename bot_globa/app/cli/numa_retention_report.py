"""Print aggregate first-week retention for new accounts, using complete Moscow days."""

import argparse
import asyncio
import json
from dataclasses import asdict
from datetime import date, datetime

from sqlalchemy import text

from app.config import get_settings
from app.db.session import create_engine, create_session_factory
from app.observability.settings import get_observability_settings
from app.services.numa_retention_report import MOSCOW, retention_report


async def _run(first_day: date, until: date | None) -> None:
    settings = get_observability_settings()
    if settings.analytics_backend != "postgres":
        raise SystemExit("Retention measurement requires PostgreSQL analytics.")
    end = until or datetime.now(MOSCOW).date()
    engine = create_engine(str(get_settings().database_url))
    try:
        async with create_session_factory(engine)() as session:
            await session.execute(text("SET TRANSACTION READ ONLY"))
            report = await retention_report(
                session,
                first_day=first_day,
                until_day=end,
                test_users=settings.analytics_test_users,
            )
        print(
            json.dumps(
                {
                    "first_day": first_day.isoformat(),
                    "until_exclusive": end.isoformat(),
                    "timezone": MOSCOW.key,
                    "days_without_personal_signals": (end - first_day).days
                    - report.days_with_personal_signals,
                    **asdict(report),
                },
                indent=2,
            )
        )
    finally:
        await engine.dispose()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--first-day",
        type=date.fromisoformat,
        required=True,
        help="First reliable full day of event coverage (YYYY-MM-DD)",
    )
    parser.add_argument(
        "--until", type=date.fromisoformat, help="Exclusive end date (default today in Moscow)"
    )
    args = parser.parse_args()
    try:
        asyncio.run(_run(args.first_day, args.until))
    except Exception:
        # Driver and settings exceptions can expose connection details or test IDs.
        # Fail at the CLI boundary without echoing the exception or bound SQL.
        parser.error("Check report dates, analytics settings and database availability.")


if __name__ == "__main__":
    main()
