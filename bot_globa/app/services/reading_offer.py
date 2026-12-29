"""A preview quotes the next action. Only the locked ledger can authorize it."""

import logging
from enum import StrEnum
from uuid import UUID

from sqlalchemy import exists, func, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.db.models import CreditReservation, CreditTransaction
from app.services.preview_entitlement import ReadingPreviewVisibility

logger = logging.getLogger(__name__)


class ReadingAction(StrEnum):
    BUY = "buy"
    USE_SESSION = "use_session"
    CHECK = "check"
    REOPEN = "reopen"


class ReadingOffers:
    def __init__(self, sessions: async_sessionmaker[AsyncSession], price: int) -> None:
        self._sessions = sessions
        self._price = price

    async def for_preview(
        self, user_id: UUID, reading_id: UUID, visibility: ReadingPreviewVisibility
    ) -> ReadingAction:
        if visibility is ReadingPreviewVisibility.FULL:
            return ReadingAction.REOPEN
        if visibility not in (ReadingPreviewVisibility.PREVIEW, ReadingPreviewVisibility.LOCKED):
            return ReadingAction.CHECK
        balance = (
            select(func.coalesce(func.sum(CreditTransaction.amount), 0))
            .where(CreditTransaction.user_id == user_id)
            .scalar_subquery()
        )
        reserved = (
            select(func.coalesce(func.sum(CreditReservation.credit_units), 0))
            .where(
                CreditReservation.user_id == user_id,
                CreditReservation.status == "active",
            )
            .scalar_subquery()
        )
        # A prior debit might still be in flight or already reversed. In both cases
        # let the existing recovery path inspect its chain before offering a new spend.
        attempted = exists().where(
            CreditTransaction.user_id == user_id,
            CreditTransaction.reading_id == reading_id,
            CreditTransaction.type == "spend",
        )
        try:
            async with self._sessions() as session:
                prior, available = (
                    await session.execute(select(attempted, balance - reserved))
                ).one()
        except SQLAlchemyError:
            logger.warning("reading_offer_unavailable")
            return ReadingAction.CHECK
        if prior:
            return ReadingAction.CHECK
        return ReadingAction.USE_SESSION if available >= self._price else ReadingAction.BUY
