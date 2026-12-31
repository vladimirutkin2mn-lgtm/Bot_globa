"""Request-local outcome signal for the Numa reading funnel.

Only internal UUIDs, an outcome code and the final delivery time are stored. The
signal never contains Telegram identifiers, question/result text or payment
secrets.
"""

from contextvars import ContextVar
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from uuid import UUID

from app.domain.conversion_experiment import FreePreviewVariant


class ReadingFunnelOutcome(StrEnum):
    PAYWALL_REQUIRED = "paywall_required"
    FULL_UNLOCKED = "full_unlocked"
    FULL_REOPENED = "full_reopened"


@dataclass(frozen=True, slots=True)
class ReadingFunnelSignal:
    outcome: ReadingFunnelOutcome
    reading_id: UUID
    user_id: UUID
    accepted_at: datetime | None = None


_current_signal: ContextVar[ReadingFunnelSignal | None] = ContextVar(
    "numa_reading_funnel_signal",
    default=None,
)


@dataclass(frozen=True, slots=True)
class FreeAnswerSignal:
    reading_id: UUID
    user_id: UUID
    variant: FreePreviewVariant | None


_free_signal: ContextVar[FreeAnswerSignal | None] = ContextVar(
    "numa_free_answer_signal", default=None
)


def record_free_answer_delivered(
    reading_id: UUID, user_id: UUID, variant: FreePreviewVariant | None
) -> None:
    """Only the substantive preview renderer knows which variant Telegram accepted."""
    _free_signal.set(FreeAnswerSignal(reading_id, user_id, variant))


def consume_free_answer_signal() -> FreeAnswerSignal | None:
    signal = _free_signal.get()
    _free_signal.set(None)
    return signal


def clear_reading_funnel_signal() -> None:
    _free_signal.set(None)
    _current_signal.set(None)


def record_reading_funnel_signal(
    outcome: ReadingFunnelOutcome,
    reading_id: UUID,
    user_id: UUID,
) -> None:
    _current_signal.set(ReadingFunnelSignal(outcome, reading_id, user_id))


def record_full_answer_delivered(reading_id: UUID, user_id: UUID) -> None:
    """Call only once Telegram accepted every part, including on an explicit replay."""
    signal = _current_signal.get()
    if signal is not None and (
        signal.outcome is not ReadingFunnelOutcome.FULL_UNLOCKED
        or signal.reading_id != reading_id
        or signal.user_id != user_id
        or signal.accepted_at is not None
    ):
        return
    outcome = signal.outcome if signal else ReadingFunnelOutcome.FULL_REOPENED
    _current_signal.set(ReadingFunnelSignal(outcome, reading_id, user_id, datetime.now(UTC)))


def consume_reading_funnel_signal() -> ReadingFunnelSignal | None:
    signal = _current_signal.get()
    _current_signal.set(None)
    return signal
