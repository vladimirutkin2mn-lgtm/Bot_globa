"""Fast contracts for continuing a manual reading story."""

from datetime import UTC, datetime, timedelta
from uuid import uuid4

from aiogram.types import InlineKeyboardMarkup

from app.bot.horoscope_flow import HOROSCOPE_FLOW, cancel_keyboard, consent_keyboard
from app.bot.persona_flows import LOVE_ORACLE_FLOW, MYSTICAL_PSYCHOLOGIST_FLOW, TAROT_FLOW
from app.bot.reading_story_context import (
    STORY_CONTINUATION_ID_KEY,
    parse_story_question,
    story_question_callback,
)
from app.bot.reading_story_continuation_handlers import (
    _CONTINUATION_FLOWS,
    _continuation_context,
    _has_included_followup,
    _parse_uuid,
    _selected_anchor,
)
from app.bot.reading_story_keyboards import (
    StoryReadingButton,
    story_continuation_cancel_keyboard,
    story_detail_keyboard,
)
from app.bot.reading_update import NEW_SESSION_PROMPT, STORY_NOTE
from app.domain.reading_history import ReadingHistoryChoice
from app.services.reading_followup import ReadingFollowUpStatus


def _callbacks(keyboard: InlineKeyboardMarkup) -> list[str]:
    return [
        callback
        for row in keyboard.inline_keyboard
        for button in row
        if (callback := button.callback_data) is not None
    ]


def _reading(*, created_at: datetime, topic: str = "decision") -> ReadingHistoryChoice:
    return ReadingHistoryChoice(
        reading_id=uuid4(),
        persona_code=TAROT_FLOW.persona_code,
        topic=topic,
        status="preview_ready",
        created_at=created_at,
    )


def test_included_followup_requires_live_remaining_question() -> None:
    for status in (
        ReadingFollowUpStatus.READY,
        ReadingFollowUpStatus.COMPLETED,
        ReadingFollowUpStatus.CORRUPTED_HISTORY,
    ):
        assert _has_included_followup(status, 1) is True
        assert _has_included_followup(status, 0) is False

    for status in (
        ReadingFollowUpStatus.EXPIRED,
        ReadingFollowUpStatus.NOT_ELIGIBLE,
        ReadingFollowUpStatus.PROCESSING,
    ):
        assert _has_included_followup(status, 2) is False


def test_current_personas_continue_through_their_existing_question_states() -> None:
    expected = {
        TAROT_FLOW.persona_code: TAROT_FLOW.states.waiting_for_question,
        LOVE_ORACLE_FLOW.persona_code: LOVE_ORACLE_FLOW.states.waiting_for_question,
        MYSTICAL_PSYCHOLOGIST_FLOW.persona_code: (
            MYSTICAL_PSYCHOLOGIST_FLOW.states.waiting_for_question
        ),
        HOROSCOPE_FLOW.persona_code: HOROSCOPE_FLOW.states.waiting_for_question,
    }
    assert {
        code: flow.states.waiting_for_question for code, flow in _CONTINUATION_FLOWS.items()
    } == expected


def test_continuation_requires_an_unambiguous_selection_regardless_of_order() -> None:
    now = datetime(2026, 9, 14, 8, 0, tzinfo=UTC)
    older = _reading(created_at=now - timedelta(days=7))
    newest = _reading(created_at=now)

    assert _selected_anchor((newest, older), None) is None
    assert _selected_anchor((older, newest), None) is None
    assert _selected_anchor((newest, older), older.reading_id) == older
    assert _selected_anchor((newest,), older.reading_id) is None
    assert _selected_anchor((older,), None) is None
    assert _selected_anchor((older,), older.reading_id) == older
    assert _selected_anchor((), None) is None


def test_selected_story_context_names_story_and_anchor_without_old_answer_text() -> None:
    anchor = _reading(created_at=datetime(2026, 9, 14, 8, 0, tzinfo=UTC))

    context = _continuation_context("Работа <осень>", anchor)

    assert "Работа &lt;осень&gt;" in context
    assert "14.09.2026" in context
    assert TAROT_FLOW.topic_labels[anchor.topic] in context
    assert STORY_CONTINUATION_ID_KEY == "reading_story_continuation_id"


def test_new_story_session_copy_explains_the_next_user_action_without_internal_details() -> None:
    assert "новый отдельный разбор" in NEW_SESSION_PROMPT
    assert "нужен 1 сеанс" in NEW_SESSION_PROMPT
    assert "добавить к этой истории" in STORY_NOTE
    assert "Старые тексты из истории" not in NEW_SESSION_PROMPT
    assert "память используется" not in NEW_SESSION_PROMPT.casefold()
    assert "prompt" not in NEW_SESSION_PROMPT.casefold()


def test_story_continuation_callbacks_fit_telegram_limit() -> None:
    story_id = uuid4()
    reading_id = uuid4()
    detail = story_detail_keyboard(
        story_id,
        (
            StoryReadingButton(
                reading_id,
                "🔮 Выбор · 11.09.2026",
                f"tarot:history:open:{reading_id}",
                full=True,
            ),
        ),
        page=0,
        has_next=False,
    )
    callbacks = _callbacks(detail)
    action = story_question_callback(story_id, reading_id)
    assert action in callbacks
    assert parse_story_question(action) == (story_id, reading_id)

    for keyboard in (
        detail,
        story_continuation_cancel_keyboard(story_id),
        consent_keyboard(),
        cancel_keyboard(),
    ):
        assert all(len(callback.encode("utf-8")) <= 64 for callback in _callbacks(keyboard))


def test_story_continuation_uuid_parser_is_strict_to_prefix_and_uuid() -> None:
    story_id = uuid4()
    assert _parse_uuid(f"stories:continue:{story_id}", "stories:continue:") == story_id
    assert _parse_uuid("stories:continue:not-a-uuid", "stories:continue:") is None
    assert _parse_uuid(f"wrong:{story_id}", "stories:continue:") is None
