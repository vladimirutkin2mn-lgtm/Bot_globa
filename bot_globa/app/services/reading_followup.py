"""Claim-fenced follow-up session included with an owned paid reading.

A paid full reading opens a 24-hour session with up to three follow-up questions.
Follow-ups explain the reading the user already paid for: they never draw new symbols,
never recalculate a chart and never charge again. Each attempt is reserved outside
provider I/O, and every terminal write is fenced by the claim ID that reserved it.
"""

import json
import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from uuid import UUID, uuid4

from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.db.models import User
from app.db.reading_followups import ReadingFollowUp
from app.db.reading_models import Reading, ReadingPrivateContent
from app.domain.love_contact import contains_contact, requests_unwanted_contact
from app.domain.love_oracle import (
    advises_no_contact,
    has_contact_boundary,
    has_personal_contact_boundary,
)
from app.domain.oracle_safety import OracleInputSafetyClassifier
from app.domain.reading import ReadingAccess, ReadingStatus
from app.domain.reading_followup import (
    SESSION_WINDOW,
    ReadingFollowUpAnswer,
    ReadingFollowUpQuestionInput,
    ReadingFollowUpResult,
    ReadingFollowUpSemanticError,
    allowed_reading_refs,
    validate_reading_followup_semantics,
)
from app.domain.reading_result import ReadingResult
from app.prompts.reading_followup import (
    KNOWN_READING_FOLLOWUP_PROMPT_VERSIONS,
    LOVE_FOLLOWUP_GUIDANCE,
    ReadingFollowUpPromptNotFoundError,
    ReadingFollowUpPromptSet,
    load_reading_followup_prompts,
    tarot_numbering_guidance,
)
from app.providers.analytics import AnalyticsClient, OracleProductEvent
from app.providers.llm.base import (
    LLMAuthenticationError,
    LLMClient,
    LLMCompletion,
    LLMInvalidRequestError,
    LLMRateLimitError,
    LLMRequest,
    LLMTimeoutError,
    LLMTransientError,
    LLMUnexpectedError,
)
from app.services.oracle_product_analytics import OracleProductAnalytics
from app.services.reading_output_safety import (
    ReadingOutputSafetyError,
    ReadingOutputSafetyValidator,
)
from app.services.reading_session_context import ReadingSessionContext, SessionTurn
from app.services.sensitive_content import (
    ContentPurpose,
    SensitiveContentCipher,
)
from app.services.stored_reading_result import owned_reading_query, validate_stored_reading

logger = logging.getLogger(__name__)

MAX_SESSION_FOLLOW_UPS = 3


class ReadingFollowUpStatus(StrEnum):
    READY = "ready"
    PROCESSING = "processing"
    SESSION_CHANGED = "session_changed"
    SUPERSEDED = "superseded"
    COMPLETED = "completed"
    EXPIRED = "expired"
    NOT_ELIGIBLE = "not_eligible"
    INVALID_QUESTION = "invalid_question"
    FAILED_RELEASED = "failed_released"
    CORRUPTED_HISTORY = "corrupted_history"


@dataclass(frozen=True, slots=True)
class ReadingFollowUpView:
    reading_id: UUID
    question: str
    answer: str
    limitations: tuple[str, ...]
    safety_high_risk: bool
    completed_at: datetime


@dataclass(frozen=True, slots=True)
class ReadingFollowUpResultView:
    status: ReadingFollowUpStatus
    view: ReadingFollowUpView | None = None
    failure_code: str | None = None
    idempotent: bool = False
    remaining_questions: int = 0
    session_expires_at: datetime | None = None
    is_love: bool = False


class _ReserveOutcome(StrEnum):
    INVALID_QUESTION = "invalid_question"
    CLAIMED = "claimed"
    PROCESSING = "processing"
    SESSION_CHANGED = "session_changed"
    COMPLETED = "completed"
    EXPIRED = "expired"
    NOT_ELIGIBLE = "not_eligible"


@dataclass(frozen=True, slots=True)
class _Reservation:
    outcome: _ReserveOutcome
    claim_id: UUID | None = None
    context_json: str = field(default="[]", repr=False)
    is_love: bool = False
    symbol_set_code: str = "none"


@dataclass(frozen=True, slots=True)
class _Metadata:
    provider: str
    model: str
    attempts: int
    input_tokens: int | None
    output_tokens: int | None
    latency_ms: int | None
    provider_request_id: str | None


class ReadingFollowUpService:
    """Reserve outside provider I/O and fence every terminal write by claim ID."""

    def __init__(
        self,
        sessions: async_sessionmaker[AsyncSession],
        cipher: SensitiveContentCipher,
        llm: LLMClient,
        analytics: AnalyticsClient,
        provider: str,
        model: str,
        *,
        prompt_version: str = "reading_followup_v1",
        lease_seconds: int = 180,
        max_question_characters: int = 1000,
        max_repair_attempts: int = 1,
        prompt_loader: Callable[[str], ReadingFollowUpPromptSet] = load_reading_followup_prompts,
    ) -> None:
        self._sessions = sessions
        self._cipher = cipher
        self._context = ReadingSessionContext(cipher)
        self._llm = llm
        self._analytics = OracleProductAnalytics(analytics)
        self._provider = provider
        self._model = model
        self._prompt_version = prompt_version
        self._lease_seconds = lease_seconds
        self._max_question_characters = max_question_characters
        self._max_repairs = max_repair_attempts
        self._prompt_loader = prompt_loader

    async def inspect(self, reading_id: UUID, user_id: UUID) -> ReadingFollowUpResultView:
        async with self._sessions() as session:
            # A damaged underlying reading can block a new answer without voiding
            # the owner's existing replay or the remaining paid question count.
            reading = await session.scalar(
                select(Reading)
                .join(User, User.id == Reading.user_id)
                .where(
                    Reading.id == reading_id,
                    Reading.user_id == user_id,
                    User.privacy_status == "active",
                )
            )
            if reading is None or not self._eligible(reading):
                return ReadingFollowUpResultView(ReadingFollowUpStatus.NOT_ELIGIBLE)

            is_love = reading.prompt_version.startswith("love-oracle-")
            expires_at = self._session_expires_at(reading)
            row = await session.scalar(
                select(ReadingFollowUp).where(ReadingFollowUp.reading_id == reading_id)
            )
            if row is not None and row.user_id != user_id:
                return ReadingFollowUpResultView(ReadingFollowUpStatus.NOT_ELIGIBLE)
            now = datetime.now(UTC)
            used = self._used_questions(row, now)
            remaining = max(MAX_SESSION_FOLLOW_UPS - used, 0)
            if expires_at <= now:
                return ReadingFollowUpResultView(
                    ReadingFollowUpStatus.EXPIRED,
                    remaining_questions=remaining,
                    session_expires_at=expires_at,
                )
            if (
                row is not None
                and row.status == "reserved"
                and not self._expired_reservation(row, now)
            ):
                return ReadingFollowUpResultView(
                    ReadingFollowUpStatus.PROCESSING,
                    remaining_questions=remaining,
                    session_expires_at=expires_at,
                )
            try:
                completed = self._context.completed(row) if row else []
            except (ValueError, TypeError):
                logger.warning("reading_followup_history_corrupted reading_id=%s", reading_id)
                return ReadingFollowUpResultView(
                    ReadingFollowUpStatus.CORRUPTED_HISTORY,
                    is_love=is_love,
                    remaining_questions=remaining,
                    session_expires_at=expires_at,
                )
            if not completed:
                status = (
                    ReadingFollowUpStatus.READY
                    if remaining > 0
                    else ReadingFollowUpStatus.COMPLETED
                )
                return ReadingFollowUpResultView(
                    status,
                    is_love=is_love,
                    remaining_questions=remaining,
                    session_expires_at=expires_at,
                )
            return ReadingFollowUpResultView(
                ReadingFollowUpStatus.COMPLETED,
                self._view(reading_id, completed[-1]),
                idempotent=True,
                is_love=is_love,
                remaining_questions=remaining,
                session_expires_at=expires_at,
            )

    async def ask(
        self,
        reading_id: UUID,
        user_id: UUID,
        question: str,
        *,
        include_session_context: bool = False,
        expected_completed_at: datetime | None = None,
    ) -> ReadingFollowUpResultView:
        try:
            parsed = ReadingFollowUpQuestionInput(question=question)
        except ValidationError:
            return ReadingFollowUpResultView(ReadingFollowUpStatus.INVALID_QUESTION)
        if (
            len(parsed.question) > self._max_question_characters
            or not OracleInputSafetyClassifier().classify(parsed.question).may_reach_persona_prompt
        ):
            return ReadingFollowUpResultView(ReadingFollowUpStatus.INVALID_QUESTION)

        reservation = await self._reserve(
            reading_id,
            user_id,
            parsed.question,
            include_session_context=include_session_context,
            expected_completed_at=expected_completed_at,
        )
        if reservation.outcome is _ReserveOutcome.INVALID_QUESTION:
            return ReadingFollowUpResultView(ReadingFollowUpStatus.INVALID_QUESTION, is_love=True)
        if reservation.outcome is _ReserveOutcome.SESSION_CHANGED:
            return ReadingFollowUpResultView(ReadingFollowUpStatus.SESSION_CHANGED)
        if reservation.outcome is _ReserveOutcome.NOT_ELIGIBLE:
            return ReadingFollowUpResultView(ReadingFollowUpStatus.NOT_ELIGIBLE)
        if reservation.outcome is _ReserveOutcome.EXPIRED:
            return await self.inspect(reading_id, user_id)
        if reservation.outcome is _ReserveOutcome.PROCESSING:
            return ReadingFollowUpResultView(ReadingFollowUpStatus.PROCESSING)
        if reservation.outcome is _ReserveOutcome.COMPLETED:
            return await self.inspect(reading_id, user_id)
        claim_id = reservation.claim_id
        if claim_id is None:
            return ReadingFollowUpResultView(ReadingFollowUpStatus.PROCESSING)

        completions: list[LLMCompletion] = []
        attempts = 0
        try:
            result = await self._load_result(reading_id, user_id, claim_id)
            if result is None:
                if not await self._release(
                    reading_id, claim_id, "reading_not_eligible", 0, completions
                ):
                    return ReadingFollowUpResultView(ReadingFollowUpStatus.SUPERSEDED)
                return ReadingFollowUpResultView(ReadingFollowUpStatus.NOT_ELIGIBLE)
            prompts = self._prompt_loader(self._prompt_version)
            reading_json = json.dumps(result.model_dump(mode="json"), ensure_ascii=False)
            system = prompts.system
            # Use only the material included in this turn. Earlier exchanges
            # are absent unless the user explicitly chose to include dialogue.
            opening = result.opening if isinstance(result, ReadingResult) else result.overview
            detect_boundary = (
                has_contact_boundary if reservation.is_love else has_personal_contact_boundary
            )
            contact_boundary = (
                detect_boundary(parsed.question, reservation.context_json)
                or detect_boundary(reading_json)
                or advises_no_contact(opening)
            )
            if reservation.is_love:
                system += LOVE_FOLLOWUP_GUIDANCE
            elif isinstance(result, ReadingResult) and result.symbols:
                system += tarot_numbering_guidance(result, reservation.symbol_set_code)
            if contact_boundary and not reservation.is_love:
                system += (
                    "\nRespect the request to stop contact. Do not suggest writing, calling, "
                    "meeting, using another channel or reaching out through an intermediary. "
                    "Offer a private step that does not require contact."
                )
            allowed = ",".join(sorted(allowed_reading_refs(result)))
            variables = {
                "question": parsed.question,
                "question_json": json.dumps(parsed.question, ensure_ascii=False),
                "session_context_json": reservation.context_json,
                "reading_json": reading_json,
                "allowed_reading_refs": allowed,
            }
            request = LLMRequest(
                system,
                prompts.request.format(**variables),
                ReadingFollowUpAnswer.model_json_schema(),
                (str(reading_id),),
                (),
                telemetry_prompt_version=self._prompt_version,
            )
            completion = await self._llm.generate_structured(request)
            attempts += 1
            completions.append(completion)
            try:
                answer = self._validate(
                    completion.payload, result, reservation.is_love, contact_boundary
                )
            except (ValidationError, ValueError, ReadingFollowUpSemanticError) as error:
                if self._max_repairs == 0:
                    raise
                if await self._load_result(reading_id, user_id, claim_id) is None:
                    # Never return another claim's answer to a superseded request.
                    if not await self._release(
                        reading_id, claim_id, "claim_expired", attempts, completions
                    ):
                        return ReadingFollowUpResultView(ReadingFollowUpStatus.SUPERSEDED)
                    return await self._track_outcome(
                        user_id,
                        reading_id,
                        ReadingFollowUpResultView(
                            ReadingFollowUpStatus.FAILED_RELEASED, failure_code="claim_expired"
                        ),
                    )
                # Only a reference/semantic error after the text checks can
                # reuse a draft. Schema failures leave its contents unchecked.
                prior_output = "{}"
                if isinstance(error, ReadingFollowUpSemanticError) and not isinstance(
                    error.__cause__, ReadingOutputSafetyError
                ):
                    prior_output = completion.payload[:20_000]
                completion = await self._llm.generate_structured(
                    LLMRequest(
                        system,
                        prompts.repair.format(
                            **variables,
                            validation_errors=",".join(self._safe_errors(error)),
                            prior_output=prior_output,
                            prior_output_json=json.dumps(prior_output, ensure_ascii=False),
                        ),
                        request.schema,
                        request.message_ids,
                        (),
                        repair=True,
                        telemetry_prompt_version=self._prompt_version,
                    )
                )
                attempts += 1
                completions.append(completion)
                answer = self._validate(
                    completion.payload, result, reservation.is_love, contact_boundary
                )
            metadata = self._metadata(completions, attempts)
            completed = await self._complete(
                reading_id,
                user_id,
                claim_id,
                answer,
                metadata,
                keep_context=include_session_context,
            )
            return await self._track_outcome(user_id, reading_id, completed)
        except ReadingFollowUpPromptNotFoundError:
            code = "prompt_not_found"
        except (ValidationError, ValueError, ReadingFollowUpSemanticError):
            code = "invalid_model_output"
        except LLMTimeoutError:
            code = "llm_timeout"
        except LLMRateLimitError:
            code = "llm_rate_limited"
        except LLMAuthenticationError:
            code = "llm_authentication_error"
        except LLMInvalidRequestError:
            code = "llm_invalid_request"
        except LLMTransientError:
            code = "llm_transient_error"
        except LLMUnexpectedError:
            code = "unexpected_provider_error"
        except Exception:
            code = "unexpected_pipeline_error"
        if not await self._release(reading_id, claim_id, code, attempts, completions):
            return ReadingFollowUpResultView(ReadingFollowUpStatus.SUPERSEDED)
        logger.warning(
            "reading_followup_failed reading_id=%s failure_code=%s",
            reading_id,
            code,
        )
        return await self._track_outcome(
            user_id,
            reading_id,
            ReadingFollowUpResultView(ReadingFollowUpStatus.FAILED_RELEASED, failure_code=code),
        )

    async def _reserve(
        self,
        reading_id: UUID,
        user_id: UUID,
        question: str,
        *,
        include_session_context: bool = False,
        expected_completed_at: datetime | None = None,
    ) -> _Reservation:
        claim_id = uuid4()
        async with self._sessions.begin() as session:
            # The first follow-up inserts a row referencing the owner. Use the
            # same lock order as a simultaneous reading replay and refund.
            owner = await session.scalar(
                select(User.id)
                .where(User.id == user_id, User.privacy_status == "active")
                .with_for_update()
            )
            if owner is None:
                return _Reservation(_ReserveOutcome.NOT_ELIGIBLE)
            reading = await session.scalar(
                owned_reading_query(reading_id, user_id).with_for_update(of=Reading)
            )
            if reading is None or not self._eligible(reading):
                return _Reservation(_ReserveOutcome.NOT_ELIGIBLE)
            is_love = reading.prompt_version.startswith("love-oracle-")
            row = await session.scalar(
                select(ReadingFollowUp)
                .where(ReadingFollowUp.reading_id == reading_id)
                .with_for_update()
            )
            if row is not None and row.user_id != user_id:
                return _Reservation(_ReserveOutcome.NOT_ELIGIBLE)
            # Both clocks must be evaluated after waiting for the locks.
            now = datetime.now(UTC)
            if self._session_expires_at(reading) <= now:
                return _Reservation(_ReserveOutcome.EXPIRED)
            if (
                row is not None
                and row.status == "reserved"
                and not self._expired_reservation(row, now)
            ):
                return _Reservation(_ReserveOutcome.PROCESSING)
            used = self._used_questions(row, now)
            if used >= MAX_SESSION_FOLLOW_UPS:
                return _Reservation(_ReserveOutcome.COMPLETED)
            # Reserve and compare the exact turn the user saw under the same locks.
            # Keep a rollback snapshot in the encrypted row, never in Telegram/FSM data.
            previous: list[SessionTurn] = []
            if row is not None and self._prompt_version == "reading_followup_v3":
                try:
                    previous = self._context.completed(row)
                except (ValueError, TypeError):
                    previous = []
            if (include_session_context or expected_completed_at is not None) and (
                not previous or previous[-1].completed_at != expected_completed_at
            ):
                return _Reservation(_ReserveOutcome.SESSION_CHANGED)
            if include_session_context and any(not turn.safe_for_context() for turn in previous):
                return _Reservation(_ReserveOutcome.SESSION_CHANGED)
            if is_love:
                # Interpret only the new request. Past questions may establish a refusal
                # only when the user chose to include this exact version of the dialogue.
                history = tuple(t.question for t in previous) if include_session_context else ()
                if contains_contact(question) or requests_unwanted_contact(
                    question, prior_questions=history
                ):
                    return _Reservation(_ReserveOutcome.INVALID_QUESTION)
            encrypted_question = self._context.encode(reading_id, user_id, question, previous)
            lease_until = now + timedelta(seconds=self._lease_seconds)
            if row is None:
                session.add(
                    ReadingFollowUp(
                        reading_id=reading_id,
                        user_id=user_id,
                        status="reserved",
                        claim_id=claim_id,
                        lease_until=lease_until,
                        question_ciphertext=encrypted_question,
                        prompt_version=self._prompt_version,
                        reservation_count=1,
                    )
                )
            else:
                row.status = "reserved"
                row.claim_id = claim_id
                row.lease_until = lease_until
                row.question_ciphertext = encrypted_question
                row.answer_ciphertext = None
                row.prompt_version = self._prompt_version
                row.reservation_count = used + 1
                row.last_failure_code = None
                row.completed_at = None
            await session.flush()
            return _Reservation(
                _ReserveOutcome.CLAIMED,
                claim_id,
                self._context.prompt_json(previous) if include_session_context else "[]",
                is_love=is_love,
                symbol_set_code=reading.symbol_set_code,
            )

    async def _load_result(
        self, reading_id: UUID, user_id: UUID, claim_id: UUID
    ) -> ReadingFollowUpResult | None:
        """Do not repeat private model input after deletion, timeout or another claim."""
        async with self._sessions() as session:
            reading = await session.scalar(
                owned_reading_query(reading_id, user_id)
                .join(ReadingFollowUp, ReadingFollowUp.reading_id == Reading.id)
                .where(
                    ReadingFollowUp.user_id == user_id,
                    ReadingFollowUp.claim_id == claim_id,
                    ReadingFollowUp.lease_until > datetime.now(UTC),
                )
            )
            if (
                reading is None
                or not self._eligible(reading)
                or self._session_expires_at(reading) <= datetime.now(UTC)
            ):
                return None
            private = await session.get(ReadingPrivateContent, reading_id)
            if private is None or private.result_ciphertext is None:
                return None
            try:
                stored = self._cipher.decrypt_json(
                    ContentPurpose.READING_RESULT,
                    private.result_ciphertext,
                )
                return validate_stored_reading(
                    stored, schema_version=reading.schema_version, topic=reading.topic
                )
            except (ValueError, TypeError):
                return None

    async def _complete(
        self,
        reading_id: UUID,
        user_id: UUID,
        claim_id: UUID,
        answer: ReadingFollowUpAnswer,
        metadata: _Metadata,
        *,
        keep_context: bool,
    ) -> ReadingFollowUpResultView:
        encrypted_answer = self._cipher.encrypt_json(
            ContentPurpose.READING_FOLLOW_UP_ANSWER,
            answer.model_dump(mode="json"),
        )
        async with self._sessions.begin() as session:
            reading = await session.scalar(
                owned_reading_query(reading_id, user_id).with_for_update(of=Reading)
            )
            if not self._eligible(reading):
                return ReadingFollowUpResultView(ReadingFollowUpStatus.NOT_ELIGIBLE)
            row = await session.scalar(
                select(ReadingFollowUp)
                .where(ReadingFollowUp.reading_id == reading_id)
                .with_for_update()
            )
            if (
                row is None
                or row.user_id != user_id
                or row.status != "reserved"
                or row.claim_id != claim_id
            ):
                return ReadingFollowUpResultView(ReadingFollowUpStatus.SUPERSEDED)
            now = datetime.now(UTC)
            expires_at = self._session_expires_at(reading)
            if expires_at <= now:
                self._restore_slot(row, "session_expired", metadata, expired=True)
                return ReadingFollowUpResultView(ReadingFollowUpStatus.EXPIRED)
            if self._expired_reservation(row, now):
                self._restore_slot(row, "lease_expired", metadata)
                return ReadingFollowUpResultView(
                    ReadingFollowUpStatus.FAILED_RELEASED, failure_code="lease_expired"
                )
            if (
                not keep_context
                or row.reservation_count >= MAX_SESSION_FOLLOW_UPS
                or answer.safety.high_risk_detected
            ):
                self._context.discard_history(row)
            row.status = "completed"
            row.answer_ciphertext = encrypted_answer
            row.claim_id = None
            row.lease_until = None
            row.completed_at = now
            row.last_failure_code = None
            self._apply_metadata(row, metadata)
            # Capture only this claim's answer before the next question can replace it.
            return ReadingFollowUpResultView(
                ReadingFollowUpStatus.COMPLETED,
                self._view(reading_id, self._context.completed(row)[-1]),
                remaining_questions=max(MAX_SESSION_FOLLOW_UPS - row.reservation_count, 0),
                session_expires_at=expires_at,
            )

    async def _release(
        self,
        reading_id: UUID,
        claim_id: UUID,
        code: str,
        attempts: int,
        completions: list[LLMCompletion],
    ) -> bool:
        """Give the session question back so provider failures never consume it."""
        metadata = self._metadata(completions, attempts)
        async with self._sessions.begin() as session:
            row = await session.scalar(
                select(ReadingFollowUp)
                .where(ReadingFollowUp.reading_id == reading_id)
                .with_for_update()
            )
            if row is None or row.status != "reserved" or row.claim_id != claim_id:
                return False
            self._restore_slot(row, code, metadata)
            return True

    def _restore_slot(
        self,
        row: ReadingFollowUp,
        code: str,
        metadata: _Metadata,
        *,
        expired: bool = False,
    ) -> None:
        if expired or not self._context.restore(row):
            row.status = "available"
            row.question_ciphertext = None
            row.answer_ciphertext = None
            row.completed_at = None
        row.claim_id = None
        row.lease_until = None
        row.last_failure_code = code
        row.reservation_count = max(row.reservation_count - 1, 0)
        self._apply_metadata(row, metadata)

    @staticmethod
    def _view(reading_id: UUID, latest: SessionTurn) -> ReadingFollowUpView:
        return ReadingFollowUpView(
            reading_id,
            latest.question,
            latest.answer.answer,
            tuple(latest.answer.limitations),
            latest.answer.safety.high_risk_detected or bool(latest.answer.safety.categories),
            latest.completed_at,
        )

    @staticmethod
    def _eligible(reading: Reading | None) -> bool:
        """A paid full reading owns one 24-hour follow-up session."""
        return bool(
            reading is not None
            and reading.status == ReadingStatus.FULL_READY.value
            and reading.access_level == ReadingAccess.FULL.value
            and reading.cost_units > 0
            and reading.full_access_transaction_id is not None
        )

    @classmethod
    def _expired_reservation(cls, row: ReadingFollowUp, now: datetime) -> bool:
        return row.status == "reserved" and (
            row.lease_until is None or cls._as_utc(row.lease_until) <= now
        )

    @classmethod
    def _used_questions(cls, row: ReadingFollowUp | None, now: datetime) -> int:
        """A reservation includes one in-flight question. An abandoned one is reusable."""
        if row is None:
            return 0
        return max(row.reservation_count - int(cls._expired_reservation(row, now)), 0)

    @classmethod
    def _session_expires_at(cls, reading: Reading | None) -> datetime:
        if reading is None:
            raise ValueError("reading is required for session expiry")
        started_at = reading.updated_at or reading.generated_at or reading.created_at
        return cls._as_utc(started_at) + SESSION_WINDOW

    @staticmethod
    def _as_utc(value: datetime) -> datetime:
        if value.tzinfo is None:
            return value.replace(tzinfo=UTC)
        return value.astimezone(UTC)

    @staticmethod
    def _validate(
        payload: str, result: ReadingFollowUpResult, is_love: bool, contact_boundary: bool
    ) -> ReadingFollowUpAnswer:
        answer = ReadingFollowUpAnswer.model_validate_json(payload)
        # Reject unsafe text before checking references. A second error in a
        # reference must not send the rejected draft back for a format repair.
        fields = [
            ("answer", answer.answer),
            *(("limitations", item) for item in answer.limitations),
        ]
        try:
            if answer.safety.categories and not answer.safety.high_risk_detected:
                raise ReadingOutputSafetyError(("output.safety:inconsistent_risk_flag",))
            ReadingOutputSafetyValidator().validate_texts(fields)
            if is_love:
                ReadingOutputSafetyValidator.check_love_texts(fields, boundary=contact_boundary)
            else:
                ReadingOutputSafetyValidator.check_contact_advice(fields, boundary=contact_boundary)
        except ReadingOutputSafetyError as error:
            raise ReadingFollowUpSemanticError(list(error.issues)) from error
        validate_reading_followup_semantics(answer, result)
        return answer

    @staticmethod
    def _safe_errors(error: Exception) -> list[str]:
        """Return schema locations only; a provider payload may quote private text."""
        if isinstance(error, ReadingFollowUpSemanticError):
            return error.issues
        if isinstance(error, ValidationError):
            # An unknown property name is itself untrusted model output.
            return [
                "extra_forbidden"
                if issue["type"] == "extra_forbidden"
                else f"{'.'.join(str(part) for part in issue['loc'])}:{issue['type']}"
                for issue in error.errors()
            ][:8]
        return ["payload:invalid_json"]

    def _metadata(self, completions: list[LLMCompletion], attempts: int) -> _Metadata:
        last = completions[-1] if completions else None
        return _Metadata(
            provider=last.provider if last is not None else self._provider,
            model=last.model if last is not None else self._model,
            attempts=attempts,
            input_tokens=sum(c.input_tokens or 0 for c in completions) or None,
            output_tokens=sum(c.output_tokens or 0 for c in completions) or None,
            latency_ms=sum(c.latency_ms or 0 for c in completions) or None,
            provider_request_id=last.provider_request_id if last is not None else None,
        )

    @staticmethod
    def _apply_metadata(row: ReadingFollowUp, metadata: _Metadata) -> None:
        row.llm_attempt_count += metadata.attempts
        row.llm_provider = metadata.provider
        row.model_name = metadata.model
        row.provider_request_id = metadata.provider_request_id
        row.input_tokens = metadata.input_tokens
        row.output_tokens = metadata.output_tokens
        row.latency_ms = metadata.latency_ms

    async def _track_outcome(
        self, user_id: UUID, reading_id: UUID, result: ReadingFollowUpResultView
    ) -> ReadingFollowUpResultView:
        """Record only committed transitions. Telemetry cannot undo a saved answer or retry."""
        if result.status is ReadingFollowUpStatus.COMPLETED and not result.idempotent:
            event = OracleProductEvent.READING_FOLLOWUP_COMPLETED
        elif result.status is ReadingFollowUpStatus.FAILED_RELEASED:
            event = OracleProductEvent.READING_FOLLOWUP_FAILED
        else:
            return result
        if self._prompt_version not in KNOWN_READING_FOLLOWUP_PROMPT_VERSIONS:
            return result
        try:
            await self._analytics.track(
                user_id,
                event,
                {
                    "reading_id": reading_id,
                    "followup_version": self._prompt_version,
                    "failure_code": result.failure_code,
                },
            )
        except Exception:
            logger.warning("reading_followup_analytics_failed event=%s", event.value)
        return result
