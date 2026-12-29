"""Persistence boundary for independent oracle readings."""

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import cast
from uuid import UUID

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import CreditTransaction, User
from app.db.reading_models import Persona, Reading, ReadingPrivateContent, ReadingSymbol
from app.domain.horoscope_topic import HoroscopeTopic
from app.domain.love_contact import contains_contact, requests_unwanted_contact
from app.domain.oracle_safety import OracleInputSafetyClassifier
from app.domain.reading import (
    ReadingAccess,
    ReadingDraftRequest,
    ReadingStatus,
    ReadingSymbolInput,
    ensure_reading_transition,
)
from app.repositories.reading_memory_extraction_jobs import enqueue_reading_memory_extraction
from app.services.sensitive_content import ContentPurpose, SensitiveContentCipher

# V1 is a user-supplied string. V2 stores only the chosen reading ID, never its text.
CONTINUATION_CONTEXT_VERSION = 2


@dataclass(frozen=True)
class FullAccessPromotion:
    reading: Reading
    newly_unlocked: bool


@dataclass(frozen=True)
class ReadingSource:
    question: str
    context: str | None
    is_continuation: bool = False


def reading_source_expired(private: ReadingPrivateContent) -> bool:
    """Enforce the deadline even before the next maintenance sweep."""
    deadline = private.content_delete_after
    return deadline is not None and deadline <= datetime.now(UTC)


class SqlAlchemyReadingRepository:
    """Own all Reading SQL and encrypted content persistence in one boundary."""

    def __init__(
        self,
        session: AsyncSession,
        cipher: SensitiveContentCipher,
        retention_days: int = 30,
    ) -> None:
        self._session = session
        self._cipher = cipher
        self._retention_days = retention_days

    async def enabled_persona(self, code: str) -> Persona | None:
        return cast(
            "Persona | None",
            await self._session.scalar(
                select(Persona).where(Persona.code == code, Persona.enabled.is_(True))
            ),
        )

    async def create_draft(
        self,
        user_id: UUID,
        persona: Persona,
        request: ReadingDraftRequest,
        *,
        reading_id: UUID | None = None,
    ) -> Reading:
        user = await self._session.scalar(
            select(User)
            .where(User.id == user_id, User.privacy_status == "active")
            .with_for_update(of=User)
        )
        if user is None:
            raise LookupError("active reading user not found")
        context: str | dict[str, str] | None = request.context
        context_version = 1 if context is not None else None
        if request.continuation_reading_id is not None:
            source = await self._previous_question(
                request.continuation_reading_id,
                user_id,
                target=(persona.code, request.topic, request.question),
            )
            if source is None or request.context is not None:
                raise LookupError("selected question is unavailable")
            context = {"continuation_reading_id": str(request.continuation_reading_id)}
            context_version = CONTINUATION_CONTEXT_VERSION
        reading = Reading(
            id=reading_id,
            user_id=user_id,
            persona_id=persona.id,
            topic=request.topic,
            status=ReadingStatus.DRAFT.value,
            access_level=ReadingAccess.NONE.value,
            cost_units=request.cost_units,
            engine_version=request.engine_version,
            prompt_version=request.prompt_version,
            schema_version=request.schema_version,
            symbol_set_code=request.symbol_set_code,
        )
        self._session.add(reading)
        await self._session.flush()
        private = ReadingPrivateContent(
            reading_id=reading.id,
            question_ciphertext=self._cipher.encrypt_json(
                ContentPurpose.READING_QUESTION, request.question
            ),
            context_ciphertext=(
                self._cipher.encrypt_json(ContentPurpose.READING_CONTEXT, context)
                if context is not None
                else None
            ),
            question_format_version=1,
            context_format_version=context_version,
            content_delete_after=datetime.now(UTC) + timedelta(days=self._retention_days),
        )
        self._session.add(private)
        await self._session.flush()
        return reading

    async def get_owned(
        self,
        reading_id: UUID,
        user_id: UUID,
        *,
        for_update: bool = False,
        include_deleted: bool = False,
    ) -> Reading | None:
        statement = (
            select(Reading)
            .join(User, User.id == Reading.user_id)
            .where(
                Reading.id == reading_id,
                Reading.user_id == user_id,
                User.privacy_status == "active",
            )
        )
        if not include_deleted:
            statement = statement.where(Reading.status != ReadingStatus.DELETED.value)
        if for_update:
            statement = statement.with_for_update(of=Reading)
        return cast("Reading | None", await self._session.scalar(statement))

    async def can_continue_from(self, reading_id: UUID, user_id: UUID) -> bool:
        return await self._previous_question(reading_id, user_id) is not None

    async def _previous_question(
        self,
        reading_id: UUID,
        user_id: UUID,
        *,
        target: tuple[str, str, str] | None = None,
    ) -> str | None:
        """Resolve one paid question, never its answer, context or ancestors."""
        private = ReadingPrivateContent
        refunded = (
            select(CreditTransaction.id)
            .where(CreditTransaction.reverses_transaction_id == Reading.full_access_transaction_id)
            .correlate(Reading)
            .exists()
        )
        row = (
            await self._session.execute(
                select(private.question_ciphertext, Persona.code, Reading.topic)
                .select_from(Reading)
                .join(User, User.id == Reading.user_id)
                .join(Persona, Persona.id == Reading.persona_id)
                .join(private, private.reading_id == Reading.id)
                .join(CreditTransaction, CreditTransaction.id == Reading.full_access_transaction_id)
                .where(
                    Reading.id == reading_id,
                    Reading.user_id == user_id,
                    User.privacy_status == "active",
                    Reading.status == ReadingStatus.FULL_READY.value,
                    Reading.access_level == ReadingAccess.FULL.value,
                    Reading.cost_units > 0,
                    CreditTransaction.reading_id == reading_id,
                    CreditTransaction.user_id == user_id,
                    CreditTransaction.type == "spend",
                    CreditTransaction.amount == -Reading.cost_units,
                    ~refunded,
                    Reading.deleted_at.is_(None),
                    private.content_deleted_at.is_(None),
                    private.result_ciphertext.is_not(None),
                    private.content_delete_after.is_(None)
                    | (private.content_delete_after > datetime.now(UTC)),
                )
            )
        ).one_or_none()
        if row is None or row.question_ciphertext is None:
            return None
        try:
            if target is not None:
                code, topic, _ = target
                if row.code != code:
                    return None
                if code == "astrologer":
                    if HoroscopeTopic.parse(row.topic).scope != HoroscopeTopic.parse(topic).scope:
                        return None
                elif row.topic != topic:
                    return None
            question = self._cipher.decrypt_json(
                ContentPurpose.READING_QUESTION, row.question_ciphertext
            )
        except (TypeError, ValueError):
            return None
        if not isinstance(question, str) or not question.strip() or contains_contact(question):
            return None
        safety = OracleInputSafetyClassifier()
        if not safety.classify(question).may_reach_persona_prompt or requests_unwanted_contact(
            question
        ):
            return None
        if target is not None:
            current = target[2]
            if not safety.classify(
                current, question
            ).may_reach_persona_prompt or requests_unwanted_contact(
                current, prior_questions=(question,)
            ):
                return None
        return question

    async def load_source(self, reading_id: UUID, user_id: UUID) -> ReadingSource | None:
        result = (
            await self._session.execute(
                select(ReadingPrivateContent, Persona.code, Reading.topic)
                .join(Reading, Reading.id == ReadingPrivateContent.reading_id)
                .join(User, User.id == Reading.user_id)
                .join(Persona, Persona.id == Reading.persona_id)
                .where(
                    Reading.id == reading_id,
                    Reading.user_id == user_id,
                    Reading.status != ReadingStatus.DELETED.value,
                    Reading.deleted_at.is_(None),
                    User.privacy_status == "active",
                )
            )
        ).one_or_none()
        if result is None:
            return None
        row, code, topic = result
        if (
            row.question_ciphertext is None
            or row.content_deleted_at is not None
            or reading_source_expired(row)
        ):
            return None
        question = self._cipher.decrypt_json(
            ContentPurpose.READING_QUESTION, row.question_ciphertext
        )
        context = (
            self._cipher.decrypt_json(ContentPurpose.READING_CONTEXT, row.context_ciphertext)
            if row.context_ciphertext is not None
            else None
        )
        if not isinstance(question, str):
            raise ValueError("invalid decrypted reading source shape")
        if row.context_format_version == CONTINUATION_CONTEXT_VERSION:
            if not isinstance(context, dict) or context.keys() != {"continuation_reading_id"}:
                return None
            value = context["continuation_reading_id"]
            if not isinstance(value, str):
                return None
            try:
                selected = UUID(value)
            except ValueError:
                return None
            if selected == reading_id:
                return None
            previous = await self._previous_question(
                selected, user_id, target=(code, topic, question)
            )
            if previous is None:
                return None
            return ReadingSource(question=question, context=previous, is_continuation=True)
        if context is not None and not isinstance(context, str):
            raise ValueError("invalid decrypted reading source shape")
        return ReadingSource(question=question, context=context)

    async def load_result(self, reading_id: UUID, user_id: UUID) -> dict[str, object] | None:
        row = await self._session.scalar(
            select(ReadingPrivateContent)
            .join(Reading, Reading.id == ReadingPrivateContent.reading_id)
            .join(User, User.id == Reading.user_id)
            .where(
                Reading.id == reading_id,
                Reading.user_id == user_id,
                Reading.status.in_(
                    (ReadingStatus.PREVIEW_READY.value, ReadingStatus.FULL_READY.value)
                ),
                User.privacy_status == "active",
            )
        )
        if row is None or row.result_ciphertext is None:
            return None
        value = self._cipher.decrypt_json(ContentPurpose.READING_RESULT, row.result_ciphertext)
        if not isinstance(value, dict):
            raise ValueError("invalid decrypted reading result shape")
        return cast("dict[str, object]", value)

    async def start_generation(self, reading_id: UUID, user_id: UUID) -> Reading:
        reading = await self._required_locked(reading_id, user_id)
        current = ReadingStatus(reading.status)
        ensure_reading_transition(current, ReadingStatus.GENERATING)
        reading.status = ReadingStatus.GENERATING.value
        reading.access_level = ReadingAccess.NONE.value
        reading.generation_started_at = datetime.now(UTC)
        reading.generated_at = None
        reading.failure_code = None
        await self._session.flush()
        return reading

    async def complete_generation(
        self,
        reading_id: UUID,
        user_id: UUID,
        result: dict[str, object],
        symbols: list[ReadingSymbolInput],
        *,
        full: bool,
    ) -> Reading:
        if full:
            raise ValueError("direct full generation requires paid promotion")
        reading = await self._required_locked(reading_id, user_id)
        target = ReadingStatus.PREVIEW_READY
        ensure_reading_transition(ReadingStatus(reading.status), target)
        self._validate_symbols(symbols)
        private = await self._private_row(reading.id)
        private.result_ciphertext = self._cipher.encrypt_json(ContentPurpose.READING_RESULT, result)
        private.result_format_version = 1
        private.content_deleted_at = None
        await self._session.execute(
            delete(ReadingSymbol).where(ReadingSymbol.reading_id == reading.id)
        )
        self._session.add_all(
            [
                ReadingSymbol(
                    reading_id=reading.id,
                    ordinal=index,
                    symbol_id=symbol.symbol_id,
                    position=symbol.position,
                    orientation=symbol.orientation.value,
                    catalog_version=symbol.catalog_version,
                )
                for index, symbol in enumerate(symbols)
            ]
        )
        reading.status = target.value
        reading.access_level = ReadingAccess.PREVIEW.value
        reading.generated_at = datetime.now(UTC)
        reading.failure_code = None
        if private.context_format_version != CONTINUATION_CONTEXT_VERSION:
            await enqueue_reading_memory_extraction(
                self._session,
                reading.id,
                reading.user_id,
            )
        await self._session.flush()
        return reading

    async def promote_full_access(
        self,
        reading_id: UUID,
        user_id: UUID,
        cost_units: int,
        transaction_id: UUID,
    ) -> FullAccessPromotion:
        """Determine the transition under the same lock that protects paid access."""
        if cost_units < 1:
            raise ValueError("paid reading cost must be positive")
        reading = await self._required_locked(reading_id, user_id)
        private = await self._private_row(reading.id)
        if private.result_ciphertext is None:
            raise RuntimeError("reading result is unavailable")
        spend = await self._session.scalar(
            select(CreditTransaction)
            .where(CreditTransaction.id == transaction_id)
            .with_for_update()
        )
        if (
            spend is None
            or spend.user_id != user_id
            or spend.reading_id != reading_id
            or spend.analysis_id is not None
            or spend.type != "spend"
            or spend.amount != -cost_units
        ):
            raise ValueError("reading spend transaction mismatch")
        refunded = await self._session.scalar(
            select(CreditTransaction.id)
            .where(CreditTransaction.reverses_transaction_id == spend.id)
            .with_for_update()
        )
        if refunded is not None:
            raise ValueError("reading spend was refunded")
        if ReadingStatus(reading.status) is ReadingStatus.FULL_READY:
            if (
                reading.full_access_transaction_id == transaction_id
                and reading.cost_units == cost_units
                and reading.access_level == ReadingAccess.FULL.value
            ):
                return FullAccessPromotion(reading, newly_unlocked=False)
            raise ValueError("reading full access transaction mismatch")
        ensure_reading_transition(ReadingStatus(reading.status), ReadingStatus.FULL_READY)
        reading.status = ReadingStatus.FULL_READY.value
        reading.access_level = ReadingAccess.FULL.value
        reading.cost_units = cost_units
        reading.full_access_transaction_id = transaction_id
        if private.context_format_version != CONTINUATION_CONTEXT_VERSION:
            await enqueue_reading_memory_extraction(
                self._session,
                reading.id,
                reading.user_id,
                reactivate_no_consent=True,
            )
        await self._session.flush()
        return FullAccessPromotion(reading, newly_unlocked=True)

    async def fail_generation(self, reading_id: UUID, user_id: UUID, failure_code: str) -> Reading:
        reading = await self._required_locked(reading_id, user_id)
        ensure_reading_transition(ReadingStatus(reading.status), ReadingStatus.FAILED)
        reading.status = ReadingStatus.FAILED.value
        reading.access_level = ReadingAccess.NONE.value
        reading.generated_at = None
        reading.failure_code = failure_code
        await self._session.flush()
        return reading

    async def delete_owned(self, reading_id: UUID, user_id: UUID) -> Reading:
        reading = await self._required_locked(reading_id, user_id)
        ensure_reading_transition(ReadingStatus(reading.status), ReadingStatus.DELETED)
        private = await self._private_row(reading.id)
        private.question_ciphertext = None
        private.context_ciphertext = None
        private.result_ciphertext = None
        private.question_format_version = None
        private.context_format_version = None
        private.result_format_version = None
        private.content_delete_after = None
        private.content_deleted_at = datetime.now(UTC)
        await self._session.execute(
            delete(ReadingSymbol).where(ReadingSymbol.reading_id == reading.id)
        )
        reading.status = ReadingStatus.DELETED.value
        reading.access_level = ReadingAccess.NONE.value
        reading.generation_started_at = None
        reading.generated_at = None
        reading.failure_code = None
        reading.deleted_at = datetime.now(UTC)
        await self._session.flush()
        return reading

    async def _required_locked(self, reading_id: UUID, user_id: UUID) -> Reading:
        reading = await self.get_owned(reading_id, user_id, for_update=True)
        if reading is None:
            raise LookupError("owned reading not found")
        return reading

    async def _private_row(self, reading_id: UUID) -> ReadingPrivateContent:
        row = await self._session.get(ReadingPrivateContent, reading_id)
        if row is None:
            raise RuntimeError("reading private content is unavailable")
        return row

    @staticmethod
    def _validate_symbols(symbols: list[ReadingSymbolInput]) -> None:
        positions = [symbol.position for symbol in symbols]
        if len(positions) != len(set(positions)):
            raise ValueError("duplicate reading symbol position")
