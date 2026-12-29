"""Idempotency for explicit personal-day buttons, without indexing private questions."""

from datetime import UTC
from uuid import UUID, uuid5

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.birth_profile_models import (
    BirthProfile,
    BirthProfileConsent,
    BirthProfilePrivateContent,
)
from app.db.models import CreditTransaction, User
from app.db.reading_models import Reading
from app.domain.birth_profile import (
    CURRENT_BIRTH_PROFILE_CONSENT_VERSION,
    BirthProfileConsentStatus,
    BirthProfileStatus,
)
from app.domain.reading import ReadingStatus


def replacement_id(reading_id: UUID) -> UUID:
    return uuid5(reading_id, "replacement")


async def personal_day_reading(
    session: AsyncSession, user_id: UUID, persona_id: UUID, topic: str, focus: str
) -> tuple[UUID, Reading | None]:
    """Serialize with profile updates and draft creation until the transaction commits."""
    owner = await session.scalar(
        select(User.id).where(User.id == user_id, User.privacy_status == "active").with_for_update()
    )
    if owner is None:
        raise LookupError("active reading user not found")
    # Consent, edits and deletion all lock the owner first. Never load birth data here.
    profile = (
        await session.execute(
            select(BirthProfile.id, BirthProfile.updated_at)
            .join(BirthProfileConsent, BirthProfileConsent.user_id == BirthProfile.user_id)
            .join(
                BirthProfilePrivateContent,
                BirthProfilePrivateContent.birth_profile_id == BirthProfile.id,
            )
            .where(
                BirthProfile.user_id == owner,
                BirthProfile.status == BirthProfileStatus.ACTIVE.value,
                BirthProfileConsent.status == BirthProfileConsentStatus.GRANTED.value,
                BirthProfileConsent.consent_version == CURRENT_BIRTH_PROFILE_CONSENT_VERSION,
                BirthProfilePrivateContent.payload_ciphertext.is_not(None),
                BirthProfilePrivateContent.content_deleted_at.is_(None),
            )
        )
    ).one_or_none()
    if profile is None:
        raise PermissionError("personal day requires an active consented profile")

    # The topic already includes the user's local day. Profile edits keep the same id.
    revision = profile.updated_at.astimezone(UTC).isoformat()
    key = f"numa:personal-day:v1:{profile.id}:{revision}:{topic}:{focus}"
    reading_id = uuid5(owner, key)
    while True:
        reading = await session.get(Reading, reading_id, with_for_update=True)
        if reading is None:
            return reading_id, None
        if reading.user_id != owner or reading.persona_id != persona_id or reading.topic != topic:
            raise LookupError("unexpected personal day identity")
        if reading.status in {ReadingStatus.DELETED.value, ReadingStatus.FAILED.value}:
            # A failure needs fresh admission. Deletion must not resurrect content
            # or reuse the old financial keys.
            reading_id = replacement_id(reading_id)
            continue
        if reading.status == ReadingStatus.FULL_READY.value:
            await _require_live_payment(session, reading)
        return reading_id, reading


async def _require_live_payment(session: AsyncSession, reading: Reading) -> None:
    """A stale full flag is insufficient after a reversal."""
    spend_id = reading.full_access_transaction_id
    spend = await session.scalar(
        select(CreditTransaction.id).where(
            CreditTransaction.id == spend_id,
            CreditTransaction.user_id == reading.user_id,
            CreditTransaction.reading_id == reading.id,
            CreditTransaction.type == "spend",
            CreditTransaction.amount == -reading.cost_units,
        )
    )
    if spend is None or await session.scalar(
        select(CreditTransaction.id).where(CreditTransaction.reverses_transaction_id == spend)
    ):
        raise PermissionError("personal day access could not be verified")
