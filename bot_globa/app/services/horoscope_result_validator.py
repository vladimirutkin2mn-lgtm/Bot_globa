"""Parse and validate fact-bound Horoscope output without exposing payload text."""

import json
from dataclasses import dataclass

from pydantic import ValidationError

from app.domain.horoscope import (
    ASTROLOGY_READING_SCHEMA_VERSION,
    AstrologyReadingResult,
    AstrologyReadingSemanticError,
    HoroscopeFactBundle,
    validate_astrology_reading_semantics,
    visible_astrology_texts,
)
from app.domain.reading_depth import DEPTH_REPAIR, REPEATED_DETAIL
from app.services.horoscope_storage import deserialize_horoscope
from app.services.presentation_limits import clamp_presentation
from app.services.reading_output_safety import (
    ReadingOutputSafetyError,
    ReadingOutputSafetyValidator,
)
from app.services.validation_issues import describe_validation_issues


class InvalidHoroscopeResultError(ValueError):
    """Safe invalid-output error containing codes and field paths only."""

    def __init__(self, code: str, issues: tuple[str, ...] = ()) -> None:
        self.code = code
        self.issues = issues
        super().__init__(code)


@dataclass(frozen=True, slots=True)
class HoroscopeResultValidation:
    result: AstrologyReadingResult
    schema_version: str


class HoroscopeResultValidator:
    """Validate JSON shape, fact references, limitations and shared output safety."""

    schema_version = ASTROLOGY_READING_SCHEMA_VERSION

    def __init__(
        self,
        output_safety: ReadingOutputSafetyValidator | None = None,
    ) -> None:
        self._output_safety = output_safety or ReadingOutputSafetyValidator()

    @classmethod
    def json_schema(cls) -> dict[str, object]:
        return AstrologyReadingResult.model_json_schema()

    def validate(
        self,
        payload: str,
        expected_facts: HoroscopeFactBundle,
    ) -> HoroscopeResultValidation:
        result = self._parse(payload)
        try:
            validate_astrology_reading_semantics(result, expected_facts)
        except AstrologyReadingSemanticError as exc:
            raise InvalidHoroscopeResultError("invalid_semantics", tuple(exc.issues)) from exc
        if set(result.limitations) != set(expected_facts.limitations):
            raise InvalidHoroscopeResultError(
                "invalid_semantics",
                ("limitations:mismatch",),
            )
        self._validate_safety(result)
        return HoroscopeResultValidation(result=result, schema_version=self.schema_version)

    def validate_envelope(
        self,
        payload: dict[str, object],
    ) -> tuple[AstrologyReadingResult, HoroscopeFactBundle]:
        """Apply the same fact binding and safety checks as a replay from history."""

        result, facts = deserialize_horoscope(payload)
        return self.validate(result.model_dump_json(), facts).result, facts

    def validate_stored(self, payload: dict[str, object]) -> HoroscopeResultValidation:
        """Validate persisted ciphertext after fact-bound validation already succeeded."""

        try:
            serialized = json.dumps(payload, ensure_ascii=False)
        except (TypeError, ValueError) as exc:
            raise InvalidHoroscopeResultError("invalid_json") from exc
        result = self._parse(serialized)
        self._validate_safety(result)
        return HoroscopeResultValidation(result=result, schema_version=self.schema_version)

    def _parse(self, payload: str) -> AstrologyReadingResult:
        try:
            parsed = json.loads(payload)
        except json.JSONDecodeError as exc:
            raise InvalidHoroscopeResultError("invalid_json") from exc
        # Layout overflow is trimmed rather than rejected: a sentence that runs long is
        # not a reason to discard a reading the user is waiting for.
        parsed = clamp_presentation(parsed, AstrologyReadingResult.model_json_schema())
        try:
            return AstrologyReadingResult.model_validate_json(
                json.dumps(parsed, ensure_ascii=False)
            )
        except ValidationError as exc:
            issues = describe_validation_issues(exc)
            raise InvalidHoroscopeResultError("invalid_schema", issues) from exc

    def _validate_safety(self, result: AstrologyReadingResult) -> None:
        try:
            self._output_safety.validate_texts(visible_astrology_texts(result))
        except ReadingOutputSafetyError as exc:
            raise InvalidHoroscopeResultError("unsafe_output", exc.issues) from exc

    @staticmethod
    def repair_instruction(error: InvalidHoroscopeResultError) -> str:
        """Create one payload-free correction instruction for a controlled retry."""

        issue_lines = "\n".join(f"- {issue}" for issue in error.issues[:20])
        suffix = f"\nDetected issues:\n{issue_lines}" if issue_lines else ""
        correction = DEPTH_REPAIR if REPEATED_DETAIL in error.issues else ""
        if error.code == "unsafe_output":
            correction = (
                " Remove guaranteed outcomes, exact future dates, third-party mind reading, "
                "diagnoses, professional directions, violence, stalking, fear-based upsells "
                "and dependency-inducing language. Use conditional reflection instead."
            )
        return (
            "Return one complete JSON object matching the supplied schema. Copy scope and "
            "facts_digest exactly, use only supplied fact_id values, and include exactly the "
            "supplied limitations. Do not write planet names, zodiac signs, houses, ascendant "
            "labels or degree values in narrative text. Do not add Markdown, commentary or "
            "extra fields."
            f"{correction}{suffix}"
        )
