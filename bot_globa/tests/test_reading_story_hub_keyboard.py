from datetime import UTC, datetime
from uuid import UUID

from app.bot.reading_story_keyboards import (
    StoryReadingButton,
    stories_hub_keyboard,
    story_detail_keyboard,
    story_folders_keyboard,
)
from app.domain.reading_story import ReadingStoryView


def test_stories_hub_prioritizes_recent_readings_and_marks_active_followup() -> None:
    now = datetime(2026, 9, 13, 12, 0, tzinfo=UTC)
    active_reading = StoryReadingButton(
        reading_id=UUID(int=1),
        title="🔮 Отношения · 13.09.2026",
        open_callback="tarot:history:open:00000000-0000-0000-0000-000000000001",
        active_followup=True,
    )
    inactive_reading = StoryReadingButton(
        reading_id=UUID(int=2),
        title="🌙 Карьера · 12.09.2026",
        open_callback="psy:history:open:00000000-0000-0000-0000-000000000002",
    )
    story = ReadingStoryView(
        id=UUID(int=3),
        title="Новая работа",
        reading_ids=(),
        created_at=now,
        updated_at=now,
    )

    keyboard = stories_hub_keyboard(
        (active_reading, inactive_reading),
        has_stories=True,
        page=0,
        has_next=False,
    )
    rows = keyboard.inline_keyboard

    assert rows[0][0].text == "🟢 🔮 Отношения · 13.09.2026"
    assert rows[0][0].callback_data == active_reading.open_callback
    assert rows[1][0].text == "🌙 Карьера · 12.09.2026"
    assert rows[1][0].callback_data == inactive_reading.open_callback
    assert rows[2][0].callback_data == "stories:all"
    assert rows[2][1].callback_data == "stories:folders:0"
    assert rows[-1][0].callback_data == "menu:home"
    assert all(
        story.title not in button.text and button.callback_data != "stories:create"
        for row in rows
        for button in row
    )

    folders = story_folders_keyboard((story,), page=0, has_next=False).inline_keyboard
    assert folders[0][0].text == "📖 Новая работа"
    assert folders[0][0].callback_data == f"stories:open:{story.id}:0"
    assert folders[-2][0].callback_data == "stories:create"
    assert folders[-1][0].callback_data == "menu:readings"


def test_story_cannot_offer_an_ambiguous_continuation_even_on_a_short_last_page() -> None:
    story_id = UUID(int=5)
    first = StoryReadingButton(
        UUID(int=6), "A", "tarot:history:open:a", active_followup=True, full=True
    )
    second = StoryReadingButton(UUID(int=7), "B", "tarot:history:open:b")
    preview = story_detail_keyboard(story_id, (second,), page=0, has_next=False)
    assert preview.inline_keyboard[0][0].callback_data == second.open_callback
    for page, has_next, items in (
        (0, False, (first, second)),
        (1, False, (first,)),
        (0, True, (first,)),
    ):
        rows = story_detail_keyboard(story_id, items, page=page, has_next=has_next).inline_keyboard
        assert rows[0][0].text == "🟢 A"
        assert rows[0][0].callback_data == first.open_callback
        assert all(button.text != "✨ Продолжить историю" for row in rows for button in row)
        assert rows[-1][0].callback_data == "stories:folders:0"
