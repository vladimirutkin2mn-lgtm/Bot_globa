"""Lifetime of an unfinished personal question in encrypted Telegram state."""

import logging
from collections.abc import Mapping
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import and_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.fsm_models import TelegramFSMState
from app.services.sensitive_content import (
    ContentPurpose,
    SensitiveContentCipher,
    SensitiveContentError,
)

logger = logging.getLogger(__name__)
PENDING = "personal_oracle_pending_question"
ROUTED = "routed_horoscope_question"
_PROFILE_FIELDS = frozenset(
    {ROUTED, "topic", "birth_date", "places", "place", "birth_time", "offsets"}
)
# Only the pending text and controls capable of resuming it belong to this deadline.
# Other FSM keys may refer to a payment, delivery, or another independent action.
_CONTROLS = frozenset(
    {
        PENDING,
        "personal_oracle_mode",
        "personal_consent_action",
        "persona_consent_destination",
        "oracle_consent_details",
        "personal_oracle_route_token",
        "forecast_choice",
        "forecast_options",
        "shared_insight_entry",
    }
)
DRAFT_STATES = (
    "OnboardingStates:waiting_for_consent",
    "IntakeStates:waiting_for_conversation",
    "HoroscopeStates:waiting_for_consent",
    "HoroscopeStates:waiting_for_birth_date",
    "HoroscopeStates:waiting_for_birth_place",
    "HoroscopeStates:waiting_for_place_choice",
    "HoroscopeStates:waiting_for_birth_time",
    "HoroscopeStates:waiting_for_time_choice",
)


def draft_text(values: Mapping[str, Any]) -> str | None:
    question = values.get(PENDING, values.get(ROUTED))
    return question if isinstance(question, str) else None


def private_state(row: TelegramFSMState) -> bool:
    return row.destiny == "default" and row.user_id == row.chat_id


def without_draft(data: Mapping[str, Any]) -> dict[str, Any]:
    removed = _CONTROLS | _PROFILE_FIELDS if ROUTED in data else _CONTROLS
    return {key: value for key, value in data.items() if key not in removed}


def deadline(row: TelegramFSMState, lifetime: timedelta) -> datetime:
    # Older encrypted records lack a submission timestamp. Their creation time is
    # a conservative lower bound. Clicking through the terms can change updated_at.
    return row.draft_expires_at or (row.created_at + lifetime)


async def cleanup_pending_questions(
    session: AsyncSession,
    *,
    cipher: SensitiveContentCipher,
    now: datetime,
    lifetime: timedelta,
    limit: int,
    dry_run: bool,
) -> tuple[int, int]:
    """Use the caller's transaction and remaining batch capacity."""
    if limit <= 0:
        return 0, 0
    model = TelegramFSMState
    rows = (
        await session.scalars(
            select(model)
            .where(
                model.destiny == "default",
                model.user_id == model.chat_id,
                model.data_ciphertext.is_not(None),
                or_(
                    model.draft_expires_at <= now,
                    and_(
                        model.draft_expires_at.is_(None),
                        # Older binaries change updated_at without indexing the
                        # new ciphertext, including after a rollback.
                        model.draft_checked_at.is_distinct_from(model.updated_at),
                        model.created_at <= now - lifetime,
                        or_(model.state.in_(DRAFT_STATES), model.state.is_(None)),
                    ),
                ),
            )
            .order_by(model.updated_at, model.created_at)
            .limit(limit)
            .with_for_update(skip_locked=True)
        )
    ).all()
    cleared = 0
    for row in rows:
        if row.data_ciphertext is None:
            continue
        try:
            values = cipher.decrypt_json(ContentPurpose.TELEGRAM_FSM_DATA, row.data_ciphertext)
        except SensitiveContentError:
            # Never destroy unknown data or block billing maintenance on a bad envelope.
            # Move the failed attempt behind other due rows. Neither expiry
            # calculation depends on updated_at. Leave the ciphertext untouched.
            if not dry_run:
                row.updated_at = now
            logger.warning("pending_question_unreadable")
            continue
        if not isinstance(values, dict):
            if not dry_run:
                row.updated_at = now
            logger.warning("pending_question_invalid_payload")
            continue
        if dry_run:
            continue
        row.draft_checked_at = row.updated_at = now
        row.draft_expires_at = None
        if draft_text(values) is None:
            continue
        kept = without_draft(values)
        row.data_ciphertext = (
            cipher.encrypt_json(ContentPurpose.TELEGRAM_FSM_DATA, kept) if kept else None
        )
        if row.state in DRAFT_STATES:
            row.state = None
        if row.state is None and not kept:
            await session.delete(row)
        cleared += 1
    return len(rows), cleared
