"""Bounded, lock-safe source and paid follow-up retention cleanup."""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from uuid import UUID

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import load_only

from app.config import Settings, get_settings
from app.db.models import Analysis, AnalysisPrivateContent
from app.db.reading_followups import ReadingFollowUp
from app.db.reading_models import Reading, ReadingPrivateContent
from app.domain.reading_followup import SESSION_WINDOW
from app.services.pending_question_retention import cleanup_pending_questions
from app.services.sensitive_content import AESGCMSensitiveContentCipher, decode_configured_key


@dataclass(frozen=True)
class RetentionResult:
    examined: int
    cleared: int


async def cleanup_expired_source(
    session: AsyncSession,
    *,
    batch_size: int = 100,
    dry_run: bool = False,
    settings: Settings | None = None,
    now: datetime | None = None,
    after_lock: Callable[[tuple[UUID, ...]], Awaitable[None]] | None = None,
) -> RetentionResult:
    cutoff = now or datetime.now(UTC)
    analyses = list(
        (
            await session.scalars(
                select(Analysis)
                .join(AnalysisPrivateContent)
                .where(
                    AnalysisPrivateContent.source_ciphertext.is_not(None),
                    AnalysisPrivateContent.source_delete_after <= cutoff,
                )
                .order_by(AnalysisPrivateContent.source_delete_after, Analysis.id)
                .limit(batch_size)
                .with_for_update(of=(Analysis, AnalysisPrivateContent), skip_locked=True)
            )
        ).all()
    )
    # Share one batch budget with legacy sources. Lock the parent and its private row
    # in the same order as account deletion, without fetching any encrypted answers.
    sources = (
        await session.scalars(
            select(ReadingPrivateContent)
            .select_from(Reading)
            .join(ReadingPrivateContent, ReadingPrivateContent.reading_id == Reading.id)
            .options(load_only(ReadingPrivateContent.reading_id))
            .where(
                ReadingPrivateContent.content_delete_after <= cutoff,
                or_(
                    ReadingPrivateContent.question_ciphertext.is_not(None),
                    ReadingPrivateContent.context_ciphertext.is_not(None),
                ),
            )
            .order_by(ReadingPrivateContent.content_delete_after, Reading.id)
            .limit(batch_size - len(analyses))
            .with_for_update(of=(Reading, ReadingPrivateContent), skip_locked=True)
        )
    ).all()
    # The paid session starts at the transition to full access. The non-null
    # Reading.updated_at is the same anchor used by ReadingFollowUpService.
    followups = (
        await session.scalars(
            select(ReadingFollowUp)
            .select_from(Reading)
            .join(ReadingFollowUp, ReadingFollowUp.reading_id == Reading.id)
            .options(
                load_only(
                    ReadingFollowUp.reading_id,
                    ReadingFollowUp.status,
                    ReadingFollowUp.reservation_count,
                )
            )
            .where(
                Reading.updated_at <= cutoff - SESSION_WINDOW,
                ReadingFollowUp.status.in_(("completed", "reserved")),
            )
            .order_by(Reading.updated_at, Reading.id)
            .limit(batch_size - len(analyses) - len(sources))
            .with_for_update(of=(Reading, ReadingFollowUp), skip_locked=True)
        )
    ).all()
    examined = len(analyses) + len(sources) + len(followups)
    if after_lock is not None:
        await after_lock(
            tuple(analysis.id for analysis in analyses)
            + tuple(row.reading_id for row in sources)
            + tuple(row.reading_id for row in followups)
        )
    resolved = settings or get_settings()
    checked, removed = await cleanup_pending_questions(
        session,
        cipher=AESGCMSensitiveContentCipher(
            decode_configured_key(resolved.content_encryption_key.get_secret_value())
        ),
        lifetime=timedelta(days=resolved.raw_content_retention_days),
        now=cutoff,
        limit=batch_size - examined,
        dry_run=dry_run,
    )
    examined += checked
    if dry_run:
        await session.rollback()
        return RetentionResult(examined, 0)
    cleared = 0
    for analysis in analyses:
        private = await session.get(AnalysisPrivateContent, analysis.id, with_for_update=True)
        if (
            private is None
            or private.source_ciphertext is None
            or private.source_delete_after is None
            or private.source_delete_after > cutoff
        ):
            continue
        private.source_ciphertext = None
        private.source_deleted_at = cutoff
        analysis.normalized_conversation_json = analysis.participants_json = None
        analysis.user_participant_label = analysis.user_goal = analysis.relationship_stage = None
        if analysis.status in {"draft", "queued", "processing"}:
            analysis.status, analysis.deleted_at = "deleted", cutoff
            analysis.report_access = "none"
        cleared += 1
    for source in sources:
        # Only explicit deletion tombstones the result and revokes access.
        source.question_ciphertext = source.context_ciphertext = None
        source.question_format_version = source.context_format_version = None
        source.content_delete_after = None
    for followup in followups:
        # Invalidate unfinished claims so a late response cannot repopulate the
        # session. Only completed questions count. Never update the paid reading.
        if followup.status == "reserved":
            followup.reservation_count = max(followup.reservation_count - 1, 0)
        followup.status = "available"
        followup.claim_id = followup.lease_until = followup.completed_at = None
        followup.question_ciphertext = followup.answer_ciphertext = None
    await session.commit()
    return RetentionResult(examined, cleared + len(sources) + len(followups) + removed)
