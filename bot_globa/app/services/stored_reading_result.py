"""Restore a typed paid reading from its frozen schema without recalculation."""

import json
from uuid import UUID

from sqlalchemy import Select, or_, select

from app.db.models import User
from app.db.reading_models import Reading
from app.domain.horoscope import AstrologyReadingResult
from app.domain.horoscope_topic import HoroscopeTopic
from app.domain.reading_result import ReadingResult
from app.services.horoscope_result_validator import HoroscopeResultValidator
from app.services.reading_result_validator import ReadingResultValidator


def owned_reading_query(reading_id: UUID, user_id: UUID) -> Select[tuple[Reading]]:
    """A Horoscope with drawn symbols cannot be replayed by the Horoscope renderer."""

    return (
        select(Reading)
        .join(User, User.id == Reading.user_id)
        .where(
            Reading.id == reading_id,
            Reading.user_id == user_id,
            User.privacy_status == "active",
            or_(
                Reading.schema_version != HoroscopeResultValidator.schema_version,
                ~Reading.symbols.any(),
            ),
        )
    )


def validate_stored_reading(
    payload: object,
    *,
    schema_version: str,
    topic: str,
) -> ReadingResult | AstrologyReadingResult:
    """Check the declared format before spending credits or sending text to the LLM."""

    if schema_version == ReadingResultValidator.schema_version:
        return ReadingResult.model_validate_json(
            json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
        )
    if schema_version != HoroscopeResultValidator.schema_version or not isinstance(payload, dict):
        raise ValueError("unsupported stored reading format")

    result, facts = HoroscopeResultValidator().validate_envelope(payload)
    if HoroscopeTopic.parse(topic) != HoroscopeTopic(facts.scope, facts.period_start):
        raise ValueError("stored horoscope does not match the reading topic")
    return result
