"""Project the owner's current follow-up allowance without copying the conversation."""

import logging
from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

from app.services.preview_entitlement import ReadingPreviewVisibility
from app.services.reading_followup import (
    ReadingFollowUpResultView,
    ReadingFollowUpService,
    ReadingFollowUpStatus,
)

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class ReadingSession:
    status: ReadingFollowUpStatus | None
    remaining: int = 0
    expires_at: datetime | None = None
    has_replay: bool = False


async def reading_session(
    followups: ReadingFollowUpService | None,
    visibility: ReadingPreviewVisibility,
    reading_id: UUID,
    user_id: UUID,
) -> ReadingSession | None:
    if visibility is not ReadingPreviewVisibility.FULL:
        return None
    state = await inspect_for_display(followups, reading_id, user_id)
    if state is None:
        return ReadingSession(None)
    return ReadingSession(
        state.status, state.remaining_questions, state.session_expires_at, state.view is not None
    )


async def inspect_for_display(
    followups: ReadingFollowUpService | None, reading_id: UUID, user_id: UUID
) -> ReadingFollowUpResultView | None:
    """Failure must neither hide a paid result nor authorize a new question."""
    if followups is None:
        return None
    try:
        return await followups.inspect(reading_id, user_id)
    except Exception:
        logger.warning("reading_session_inspection_failed")
        return None
