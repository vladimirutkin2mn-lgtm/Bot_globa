"""Graceful periodic maintenance for retention cleanup."""

import asyncio
import contextlib
import logging
import signal
from dataclasses import dataclass, field

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.config import Settings, get_settings
from app.db.session import create_engine, create_session_factory
from app.deployment import DeploymentSettings, get_deployment_settings
from app.logging import configure_logging
from app.services.credits_service import CreditsService
from app.services.deletion_renewals import expire_recipients
from app.services.retention import RetentionResult, cleanup_expired_source
from app.services.subscription_credit_expiry import ExpirySweepResult, expire_closed_periods

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class MaintenanceResult:
    retention: RetentionResult
    expiry: ExpirySweepResult = field(default_factory=ExpirySweepResult)


async def run_once(
    sessions: async_sessionmaker[AsyncSession],
    deployment: DeploymentSettings,
    *,
    settings: Settings | None = None,
) -> MaintenanceResult:
    """Run one bounded retention iteration and settle any closed subscription period."""
    await expire_recipients(sessions, deployment.maintenance_batch_size)
    async with sessions() as session:
        retention = await cleanup_expired_source(
            session,
            batch_size=deployment.maintenance_batch_size,
            settings=settings,
        )
    expiry = await expire_closed_periods(
        sessions,
        CreditsService(sessions),
        batch_size=deployment.maintenance_batch_size,
    )
    return MaintenanceResult(retention, expiry)


async def run(
    settings: Settings | None = None,
    deployment: DeploymentSettings | None = None,
    stop: asyncio.Event | None = None,
) -> None:
    """Run maintenance until SIGTERM/SIGINT and finish the active iteration before exit."""
    resolved = settings or get_settings()
    runtime = deployment or get_deployment_settings()
    configure_logging(resolved.log_level)
    engine = create_engine(str(resolved.database_url))
    sessions = create_session_factory(engine)
    stopped = stop or asyncio.Event()
    loop = asyncio.get_running_loop()
    if stop is None:
        for sig in (signal.SIGTERM, signal.SIGINT):
            loop.add_signal_handler(sig, stopped.set)
    try:
        while not stopped.is_set():
            try:
                result = await run_once(sessions, runtime, settings=resolved)
                logger.info(
                    "maintenance_iteration retention_examined=%s retention_cleared=%s "
                    "expiry_examined=%s expiry_credits=%s",
                    result.retention.examined,
                    result.retention.cleared,
                    result.expiry.examined,
                    result.expiry.expired_credits,
                )
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("maintenance_iteration_failed")
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(stopped.wait(), timeout=runtime.maintenance_interval_seconds)
    finally:
        await engine.dispose()


def main() -> None:
    asyncio.run(run())


if __name__ == "__main__":
    main()
