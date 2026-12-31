"""Generate, validate and persist Horoscope readings bound to calculated facts."""

import asyncio
import json
import logging
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date
from enum import StrEnum
from typing import Protocol
from uuid import UUID

from app.domain.horoscope import (
    AstrologyReadingResult,
    HoroscopeFactBundle,
    HoroscopeLimitation,
    HoroscopeScope,
    visible_astrology_texts,
)
from app.domain.horoscope_topic import HoroscopeTopic
from app.domain.natal_chart import NATAL_CHART_ENGINE_VERSION
from app.domain.reading import ReadingSymbolInput
from app.domain.reading_depth import REPEATED_DETAIL, horoscope_adds_detail
from app.domain.reading_generation import (
    CONTINUATION_INSTRUCTION,
    ReadingGenerationClaim,
    ReadingGenerationClaimStatus,
    ReadingGenerationContext,
    ReadingGenerationFinalizeStatus,
)
from app.observability.oracle_quality import OracleQualityObserver, elapsed_ms
from app.prompts.horoscope import (
    HoroscopePromptNotFoundError,
    HoroscopePromptSet,
    load_horoscope_prompts,
)
from app.prompts.reading import CONTACT_REFUSAL_GUIDANCE
from app.providers.analytics import OracleProductEvent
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
from app.services.horoscope_result_validator import (
    HoroscopeResultValidation,
    HoroscopeResultValidator,
    InvalidHoroscopeResultError,
)
from app.services.horoscope_storage import (
    InvalidStoredHoroscopeError,
    serialize_horoscope,
)
from app.services.natal_chart import BirthProfileUnavailableError
from app.services.oracle_product_analytics import (
    OracleAnalyticsValue,
    OracleProductAnalytics,
)
from app.services.reading_output_safety import (
    ContactPolicy,
    ReadingOutputSafetyError,
    ReadingOutputSafetyValidator,
)

logger = logging.getLogger(__name__)


class HoroscopeGenerationStatus(StrEnum):
    COMPLETED = "completed"
    FAILED = "failed"
    ALREADY_PROCESSING = "already_processing"
    NOT_READY = "not_ready"
    PERSONA_DISABLED = "persona_disabled"
    DELETED = "deleted"
    NOT_FOUND = "not_found"
    CORRUPTED_RESULT = "corrupted_result"


@dataclass(frozen=True, slots=True)
class HoroscopeGenerationResult:
    status: HoroscopeGenerationStatus
    result: AstrologyReadingResult | None = None
    facts: HoroscopeFactBundle | None = None
    failure_code: str | None = None
    attempt_count: int = 0
    repair_used: bool = False
    idempotent: bool = False
    provider: str | None = None
    model: str | None = None


class HoroscopeGenerationStore(Protocol):
    async def claim_preview(
        self, reading_id: UUID, user_id: UUID, *, allow_retry: bool = True
    ) -> ReadingGenerationClaim: ...

    async def complete_preview(
        self,
        reading_id: UUID,
        user_id: UUID,
        result: dict[str, object],
        symbols: tuple[ReadingSymbolInput, ...],
    ) -> ReadingGenerationFinalizeStatus: ...

    async def fail_generation(
        self,
        reading_id: UUID,
        user_id: UUID,
        failure_code: str,
    ) -> ReadingGenerationFinalizeStatus: ...


class HoroscopeFactsProvider(Protocol):
    async def calculate_for_user(
        self,
        user_id: UUID,
        scope: HoroscopeScope,
        *,
        reference_date: date | None = None,
    ) -> HoroscopeFactBundle: ...


class HoroscopeGenerationService:
    """Provider-neutral Horoscope generation with one optional payload-free repair."""

    def __init__(
        self,
        store: HoroscopeGenerationStore,
        llm: LLMClient,
        facts: HoroscopeFactsProvider,
        *,
        max_repair_attempts: int = 1,
        prompt_loader: Callable[[str], HoroscopePromptSet] = load_horoscope_prompts,
        validator: HoroscopeResultValidator | None = None,
        analytics: OracleProductAnalytics | None = None,
        quality_observer: OracleQualityObserver | None = None,
    ) -> None:
        if max_repair_attempts not in {0, 1}:
            raise ValueError("Horoscope generation allows at most one repair attempt")
        self._store = store
        self._llm = llm
        self._facts = facts
        self._max_repairs = max_repair_attempts
        self._prompt_loader = prompt_loader
        self._validator = validator or HoroscopeResultValidator()
        self._analytics = analytics
        self._quality_observer = quality_observer

    async def generate_preview(
        self,
        reading_id: UUID,
        user_id: UUID,
        *,
        allow_retry: bool = True,
    ) -> HoroscopeGenerationResult:
        claim = await self._store.claim_preview(reading_id, user_id, allow_retry=allow_retry)
        if claim.status is ReadingGenerationClaimStatus.READY:
            return self._ready_result(claim)
        mapped = self._map_claim(claim.status)
        if mapped is not None:
            return HoroscopeGenerationResult(mapped)
        if claim.context is None:
            return HoroscopeGenerationResult(
                HoroscopeGenerationStatus.FAILED,
                failure_code="invalid_generation_claim",
            )
        context = claim.context
        attempts = 0
        completion: LLMCompletion | None = None
        try:
            if context.persona_code != "astrologer":
                return await self._fail_observed(
                    context,
                    "persona_mismatch",
                    attempts,
                    completion,
                )
            if context.engine_version != "astrology-calculation-v1":
                return await self._fail_observed(
                    context,
                    "engine_version_mismatch",
                    attempts,
                    completion,
                )
            if context.schema_version != self._validator.schema_version:
                return await self._fail_observed(
                    context,
                    "schema_version_mismatch",
                    attempts,
                    completion,
                )
            topic = HoroscopeTopic.parse(context.topic)
            scope = topic.scope
            prompts = self._prompt_loader(context.prompt_version)
            facts = await self._calculate_facts(
                context,
                scope,
                reference_date=topic.reference_date,
            )
            policy = ContactPolicy.for_input(context.question, context.context)
            user_prompt = self._user_prompt(context.question, context.context, facts, prompts)
            if context.is_continuation:
                user_prompt = f"{CONTINUATION_INSTRUCTION}\n{user_prompt}"
            request = LLMRequest(
                system_prompt=prompts.system,
                user_prompt=user_prompt,
                schema=self._validator.json_schema(),
                message_ids=(str(reading_id),),
                participant_labels=(),
                telemetry_persona_code=context.persona_code,
                telemetry_prompt_version=context.prompt_version,
            )
            attempts += 1
            completion = await self._llm.generate_structured(request)
            try:
                validated = self._validate_generated(completion.payload, facts, policy)
            except InvalidHoroscopeResultError as error:
                if self._max_repairs == 0:
                    raise
                attempts += 1
                completion = await self._llm.generate_structured(
                    LLMRequest(
                        system_prompt=prompts.system,
                        user_prompt=(
                            f"{user_prompt}\n\nCORRECTION_INSTRUCTION:\n"
                            f"{self._validator.repair_instruction(error)}"
                        ),
                        schema=request.schema,
                        message_ids=request.message_ids,
                        participant_labels=request.participant_labels,
                        repair=True,
                        telemetry_persona_code=context.persona_code,
                        telemetry_prompt_version=context.prompt_version,
                    )
                )
                validated = self._validate_generated(completion.payload, facts, policy)
            finalized = await self._store.complete_preview(
                reading_id,
                user_id,
                serialize_horoscope(validated.result, facts),
                (),
            )
            if finalized is not ReadingGenerationFinalizeStatus.COMPLETED:
                return self._finalize_conflict(finalized, attempts, completion)
            logger.info(
                "horoscope_generation_completed reading_id=%s provider=%s model=%s "
                "prompt_version=%s facts_version=%s fact_count=%s attempt=%s",
                reading_id,
                completion.provider,
                completion.model,
                context.prompt_version,
                facts.facts_version,
                len(facts.facts),
                attempts,
            )
            time_precision = (
                "date_only"
                if HoroscopeLimitation.BIRTH_TIME_UNKNOWN in facts.limitations
                else "exact"
            )
            await self._track(
                user_id,
                OracleProductEvent.ASTROLOGY_CALCULATION_COMPLETED,
                {
                    "scope_code": facts.scope,
                    "chart_schema_version": facts.natal_schema_version,
                    "engine_version": facts.natal_engine_version,
                    "time_precision": time_precision,
                    "house_system": "equal-house-v1" if time_precision == "exact" else None,
                },
            )
            await self._track(
                user_id,
                OracleProductEvent.READING_PREVIEW_READY,
                {
                    "reading_id": reading_id,
                    "persona_code": context.persona_code,
                    "topic_code": context.topic,
                    "engine_version": context.engine_version,
                    "prompt_version": context.prompt_version,
                    "schema_version": context.schema_version,
                    "attempt_count": attempts,
                    "repair_used": attempts > 1,
                    "memory_count": 0,
                },
            )
            await self._observe_generation(
                context,
                status_code="completed",
                attempts=attempts,
            )
            return HoroscopeGenerationResult(
                HoroscopeGenerationStatus.COMPLETED,
                result=validated.result,
                facts=facts,
                attempt_count=attempts,
                repair_used=attempts > 1,
                provider=completion.provider,
                model=completion.model,
            )
        except asyncio.CancelledError:
            try:
                await self._store.fail_generation(
                    reading_id,
                    user_id,
                    "generation_cancelled",
                )
            finally:
                raise
        except HoroscopePromptNotFoundError:
            return await self._fail_observed(
                context,
                "prompt_not_found",
                attempts,
                completion,
            )
        except BirthProfileUnavailableError:
            return await self._fail_observed(
                context,
                "birth_profile_unavailable",
                attempts,
                completion,
            )
        except InvalidHoroscopeResultError as error:
            # Field paths and codes only, never generated or private text, so a rejection
            # can be diagnosed from the logs without reproducing the call.
            logger.warning(
                "horoscope_output_rejected reading_id=%s code=%s issues=%s",
                reading_id,
                error.code,
                ";".join(error.issues[:20]),
            )
            return await self._fail_observed(
                context,
                f"horoscope_{error.code}",
                attempts,
                completion,
            )
        except LLMTimeoutError:
            return await self._fail_observed(context, "llm_timeout", attempts, completion)
        except LLMRateLimitError:
            return await self._fail_observed(
                context,
                "llm_rate_limited",
                attempts,
                completion,
            )
        except LLMAuthenticationError:
            return await self._fail_observed(
                context,
                "llm_authentication_error",
                attempts,
                completion,
            )
        except LLMInvalidRequestError:
            return await self._fail_observed(
                context,
                "llm_invalid_request",
                attempts,
                completion,
            )
        except LLMTransientError:
            return await self._fail_observed(
                context,
                "llm_transient_error",
                attempts,
                completion,
            )
        except LLMUnexpectedError:
            return await self._fail_observed(
                context,
                "unexpected_provider_error",
                attempts,
                completion,
            )
        except (TypeError, ValueError):
            return await self._fail_observed(
                context,
                "invalid_generation_input",
                attempts,
                completion,
            )
        except Exception:
            return await self._fail_observed(
                context,
                "unexpected_pipeline_error",
                attempts,
                completion,
            )

    async def _calculate_facts(
        self,
        context: ReadingGenerationContext,
        scope: HoroscopeScope,
        *,
        reference_date: date | None,
    ) -> HoroscopeFactBundle:
        started = time.perf_counter_ns()
        try:
            facts = await self._facts.calculate_for_user(
                context.user_id,
                scope,
                reference_date=reference_date,
            )
        except BirthProfileUnavailableError:
            await self._observe_astrology(
                context,
                scope,
                engine_version=NATAL_CHART_ENGINE_VERSION,
                status_code="failed",
                latency_ms=elapsed_ms(started),
                failure_code="birth_profile_unavailable",
            )
            raise
        except Exception:
            await self._observe_astrology(
                context,
                scope,
                engine_version=NATAL_CHART_ENGINE_VERSION,
                status_code="failed",
                latency_ms=elapsed_ms(started),
                failure_code="astrology_calculation_failed",
            )
            raise
        await self._observe_astrology(
            context,
            scope,
            engine_version=facts.natal_engine_version,
            status_code="completed",
            latency_ms=elapsed_ms(started),
        )
        return facts

    async def _observe_astrology(
        self,
        context: ReadingGenerationContext,
        scope: HoroscopeScope,
        *,
        engine_version: str,
        status_code: str,
        latency_ms: int,
        failure_code: str | None = None,
    ) -> None:
        if self._quality_observer is None:
            return
        await self._quality_observer.astrology(
            persona_code=context.persona_code,
            scope_code=scope.value,
            engine_version=engine_version,
            status_code=status_code,
            latency_ms=latency_ms,
            failure_code=failure_code,
        )

    def _ready_result(self, claim: ReadingGenerationClaim) -> HoroscopeGenerationResult:
        if claim.ready is None or claim.ready.symbols:
            return HoroscopeGenerationResult(HoroscopeGenerationStatus.CORRUPTED_RESULT)
        try:
            result, facts = self._validator.validate_envelope(claim.ready.payload)
        except (InvalidStoredHoroscopeError, InvalidHoroscopeResultError):
            return HoroscopeGenerationResult(HoroscopeGenerationStatus.CORRUPTED_RESULT)
        return HoroscopeGenerationResult(
            HoroscopeGenerationStatus.COMPLETED,
            result=result,
            facts=facts,
            idempotent=True,
        )

    @staticmethod
    def _map_claim(
        status: ReadingGenerationClaimStatus,
    ) -> HoroscopeGenerationStatus | None:
        values = {
            ReadingGenerationClaimStatus.ALREADY_PROCESSING: (
                HoroscopeGenerationStatus.ALREADY_PROCESSING
            ),
            ReadingGenerationClaimStatus.NOT_READY: HoroscopeGenerationStatus.NOT_READY,
            ReadingGenerationClaimStatus.PERSONA_DISABLED: (
                HoroscopeGenerationStatus.PERSONA_DISABLED
            ),
            ReadingGenerationClaimStatus.DELETED: HoroscopeGenerationStatus.DELETED,
            ReadingGenerationClaimStatus.NOT_FOUND: HoroscopeGenerationStatus.NOT_FOUND,
            ReadingGenerationClaimStatus.CORRUPTED_RESULT: (
                HoroscopeGenerationStatus.CORRUPTED_RESULT
            ),
        }
        return values.get(status)

    def _validate_generated(
        self, payload: str, facts: HoroscopeFactBundle, policy: ContactPolicy
    ) -> HoroscopeResultValidation:
        validated = self._validator.validate(payload, facts)
        try:
            ReadingOutputSafetyValidator.check_contact_advice(
                visible_astrology_texts(validated.result), boundary=policy.boundary
            )
            policy.check_lead("overview", validated.result.overview)
        except ReadingOutputSafetyError as error:
            raise InvalidHoroscopeResultError("unsafe_output", error.issues) from error
        # The shorter preview is a subset. Stored results bypass this draft-only gate.
        if not horoscope_adds_detail(validated.result):
            raise InvalidHoroscopeResultError("invalid_semantics", (REPEATED_DETAIL,))
        return validated

    @staticmethod
    def _user_prompt(
        question: str,
        context: str | None,
        facts: HoroscopeFactBundle,
        prompts: HoroscopePromptSet,
    ) -> str:
        input_payload = {
            "scope": facts.scope.value,
            "facts_digest": facts.digest(),
            "user_question": question,
            "optional_context": context,
        }
        instruction = prompts.request_instruction
        if ContactPolicy.for_input(question, context).refusal:
            instruction = f"{instruction} {CONTACT_REFUSAL_GUIDANCE}"
        return (
            f"{instruction}\n\nINPUT_JSON:\n"
            f"{json.dumps(input_payload, ensure_ascii=False, separators=(',', ':'))}\n\n"
            "FACT_BUNDLE_JSON:\n"
            f"{json.dumps(facts.payload(), ensure_ascii=False, separators=(',', ':'))}"
        )

    async def _fail_observed(
        self,
        context: ReadingGenerationContext,
        failure_code: str,
        attempts: int,
        completion: LLMCompletion | None,
    ) -> HoroscopeGenerationResult:
        result = await self._fail(
            context.reading_id,
            context.user_id,
            failure_code,
            attempts,
            completion,
        )
        if result.status is HoroscopeGenerationStatus.FAILED:
            await self._observe_generation(
                context,
                status_code="failed",
                attempts=attempts,
                failure_code=failure_code,
            )
        return result

    async def _observe_generation(
        self,
        context: ReadingGenerationContext,
        *,
        status_code: str,
        attempts: int,
        failure_code: str | None = None,
    ) -> None:
        if self._quality_observer is None:
            return
        await self._quality_observer.generation(
            persona_code=context.persona_code,
            prompt_version=context.prompt_version,
            status_code=status_code,
            attempt_count=attempts,
            repair_used=attempts > 1,
            failure_code=failure_code,
        )

    async def _fail(
        self,
        reading_id: UUID,
        user_id: UUID,
        failure_code: str,
        attempts: int,
        completion: LLMCompletion | None,
    ) -> HoroscopeGenerationResult:
        finalized = await self._store.fail_generation(reading_id, user_id, failure_code)
        if finalized is ReadingGenerationFinalizeStatus.DELETED:
            return HoroscopeGenerationResult(HoroscopeGenerationStatus.DELETED)
        if finalized is ReadingGenerationFinalizeStatus.NOT_FOUND:
            return HoroscopeGenerationResult(HoroscopeGenerationStatus.NOT_FOUND)
        logger.warning(
            "horoscope_generation_failed reading_id=%s provider=%s model=%s "
            "attempt=%s failure_code=%s finalize_status=%s",
            reading_id,
            completion.provider if completion else "unknown",
            completion.model if completion else "unknown",
            attempts,
            failure_code,
            finalized.value,
        )
        return HoroscopeGenerationResult(
            HoroscopeGenerationStatus.FAILED,
            failure_code=failure_code,
            attempt_count=attempts,
            repair_used=attempts > 1,
            provider=completion.provider if completion else None,
            model=completion.model if completion else None,
        )

    @staticmethod
    def _finalize_conflict(
        status: ReadingGenerationFinalizeStatus,
        attempts: int,
        completion: LLMCompletion,
    ) -> HoroscopeGenerationResult:
        mapped = {
            ReadingGenerationFinalizeStatus.DELETED: HoroscopeGenerationStatus.DELETED,
            ReadingGenerationFinalizeStatus.NOT_FOUND: HoroscopeGenerationStatus.NOT_FOUND,
        }.get(status, HoroscopeGenerationStatus.FAILED)
        return HoroscopeGenerationResult(
            mapped,
            failure_code=(
                "generation_state_conflict"
                if status is ReadingGenerationFinalizeStatus.STATE_CONFLICT
                else None
            ),
            attempt_count=attempts,
            repair_used=attempts > 1,
            provider=completion.provider,
            model=completion.model,
        )

    async def _track(
        self,
        user_id: UUID,
        event: OracleProductEvent,
        properties: dict[str, OracleAnalyticsValue | None],
    ) -> None:
        if self._analytics is None:
            return
        try:
            await self._analytics.track(user_id, event, properties)
        except Exception:
            logger.warning("oracle_analytics_failed event=%s", event.value)
