"""Bounded dialogue carried by the existing encrypted follow-up row, never by user memory."""

import json
from uuid import UUID

from pydantic import AwareDatetime, Field

from app.db.reading_followups import ReadingFollowUp
from app.domain.oracle_safety import OracleInputSafetyClassifier
from app.domain.reading_followup import QuestionText, ReadingFollowUpAnswer, StrictModel
from app.services.sensitive_content import ContentPurpose, SensitiveContentCipher


class SessionTurn(StrictModel):
    """A successful turn, including the exact fields needed to undo a failed reservation."""

    question: QuestionText
    answer: ReadingFollowUpAnswer
    completed_at: AwareDatetime

    def safe_for_context(self) -> bool:
        return (
            not self.answer.safety.high_risk_detected
            and not self.answer.safety.categories
            and OracleInputSafetyClassifier()
            .classify(self.question, self.answer.answer)
            .may_reach_persona_prompt
        )


class _Question(StrictModel):
    reading_id: UUID
    user_id: UUID
    question: QuestionText
    previous: list[SessionTurn] = Field(max_length=2)


class ReadingSessionContext:
    """Keep the last good answer recoverable while a new claim owns the single row."""

    def __init__(self, cipher: SensitiveContentCipher) -> None:
        self._cipher = cipher

    def encode(
        self, reading_id: UUID, user_id: UUID, question: str, previous: list[SessionTurn]
    ) -> bytes:
        data = _Question(
            reading_id=reading_id, user_id=user_id, question=question, previous=previous
        )
        return self._cipher.encrypt_json(
            ContentPurpose.READING_FOLLOW_UP_QUESTION, data.model_dump(mode="json")
        )

    def _decode(self, row: ReadingFollowUp) -> _Question:
        if row.question_ciphertext is None:
            raise ValueError("missing follow-up question")
        raw = self._cipher.decrypt_json(
            ContentPurpose.READING_FOLLOW_UP_QUESTION, row.question_ciphertext
        )
        if isinstance(raw, dict) and set(raw) == {"question"}:
            # Legacy records have one question, authenticated through the owning row.
            return _Question(
                reading_id=row.reading_id,
                user_id=row.user_id,
                question=raw["question"],
                previous=[],
            )
        saved = _Question.model_validate_json(json.dumps(raw))
        if saved.reading_id != row.reading_id or saved.user_id != row.user_id:
            raise ValueError("mismatched follow-up context")
        return saved

    def completed(self, row: ReadingFollowUp) -> list[SessionTurn]:
        """Only completed answers count. An abandoned question is never part of the prompt."""
        if row.status == "available":
            return []
        saved = self._decode(row)
        if row.status == "reserved":
            return saved.previous
        if row.answer_ciphertext is None or row.completed_at is None:
            raise ValueError("incomplete follow-up answer")
        # Decryption returns JSON scalars. Strict validation in Python mode
        # would reject a saved safety category because it is an enum on the model.
        raw = self._cipher.decrypt_json(
            ContentPurpose.READING_FOLLOW_UP_ANSWER, row.answer_ciphertext
        )
        answer = ReadingFollowUpAnswer.model_validate_json(json.dumps(raw))
        latest = SessionTurn(question=saved.question, answer=answer, completed_at=row.completed_at)
        return [*saved.previous, latest]

    def discard_history(self, row: ReadingFollowUp) -> None:
        current = self._decode(row)
        if current.previous:
            row.question_ciphertext = self.encode(row.reading_id, row.user_id, current.question, [])

    def restore(self, row: ReadingFollowUp) -> bool:
        """Undo the abandoned claim without changing the replay button's timestamp."""
        try:
            turns = self.completed(row)
        except (TypeError, ValueError):
            return False
        if not turns:
            return False
        latest = turns.pop()
        row.status = "completed"
        row.question_ciphertext = self.encode(row.reading_id, row.user_id, latest.question, turns)
        row.answer_ciphertext = self._cipher.encrypt_json(
            ContentPurpose.READING_FOLLOW_UP_ANSWER, latest.answer.model_dump(mode="json")
        )
        row.completed_at = latest.completed_at
        return True

    @staticmethod
    def prompt_json(turns: list[SessionTurn]) -> str:
        return json.dumps(
            [{"question": turn.question, "answer": turn.answer.answer} for turn in turns],
            ensure_ascii=False,
        )
