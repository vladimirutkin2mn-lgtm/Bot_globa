"""The timeline and optional folders open the exact same owned reading."""

from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from aiogram.types import CallbackQuery, InlineKeyboardMarkup

from app.bot import reading_story_handlers as stories
from app.bot.reading_story_context import story_question_callback
from app.bot.reading_story_continuation_handlers import continue_story
from app.domain.reading_history import ReadingHistoryChoice, ReadingHistoryChoicePage
from app.domain.reading_story import ReadingStoryView
from app.services.reading_followup import ReadingFollowUpResultView, ReadingFollowUpStatus
from tests.test_reading_followup_delivery import _OWNER, _USER, ChatSession, _message

_NOW = datetime(2026, 12, 29, 22, 0, tzinfo=UTC)


def _choice(minutes: int, *, status: str = "full_ready") -> ReadingHistoryChoice:
    return ReadingHistoryChoice(
        uuid4(), "tarot_reader", "decision", status, _NOW + timedelta(minutes=minutes)
    )


class Timeline:
    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.chat = ChatSession(monkeypatch)
        monkeypatch.setattr(stories, "show_screen", self.chat.screen)
        self.store = AsyncMock()
        self.store.has_stories.return_value = False
        self.history = AsyncMock()

    async def click(self, data: str, chat_type: str = "private") -> None:
        query = CallbackQuery(
            id="cb", chat_instance="chat", from_user=_USER, message=_message(chat_type), data=data
        )
        await stories.router.propagate_event(
            "callback_query",
            query,
            state=self.chat.state,
            onboarding=self.chat.onboarding,
            reading_stories=self.store,
            reading_history=self.history,
            reading_followups=self.chat.service,
        )

    def buttons(self) -> dict[str, str]:
        markup: InlineKeyboardMarkup = self.chat.screen.await_args_list[-1].kwargs["reply_markup"]
        return {
            button.callback_data: button.text
            for row in markup.inline_keyboard
            for button in row
            if button.callback_data
        }


async def test_active_earlier_reading_can_be_chosen_in_timeline_and_folder(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ui = Timeline(monkeypatch)
    newer, earlier = _choice(60), _choice(0)
    items = (newer, earlier)
    newer_key = f"tarot:history:open:{newer.reading_id}"
    earlier_key = f"tarot:history:open:{earlier.reading_id}"
    folder = ReadingStoryView(
        uuid4(), "Личная тема", (newer.reading_id, earlier.reading_id), _NOW, _NOW
    )
    ui.store.has_stories.return_value = True
    ui.store.list_for_user.return_value = [folder]
    ui.store.get.return_value = folder
    ui.history.list_ready_all.return_value = ReadingHistoryChoicePage(items, 0, 6, True)
    ui.history.ready_metadata.return_value = items

    def status(*, reading_id: UUID, user_id: UUID) -> ReadingFollowUpResultView:
        assert user_id == _OWNER
        return ReadingFollowUpResultView(
            ReadingFollowUpStatus.COMPLETED,
            remaining_questions=2 if reading_id == earlier.reading_id else 0,
        )

    ui.chat.service.inspect.side_effect = status
    await ui.click("menu:readings")
    buttons = ui.buttons()
    assert list(buttons)[:2] == [newer_key, earlier_key]
    assert "30.12.2026 02:00" in buttons[newer_key] and buttons[newer_key].startswith("🔓")
    assert "30.12.2026 01:00" in buttons[earlier_key] and buttons[earlier_key].startswith("🟢")
    assert "московское" in ui.chat.screen.await_args_list[-1].args[2]
    assert "stories:folders:0" in buttons and "stories:create" not in buttons
    assert "stories:page:1" in buttons
    ui.store.list_for_user.assert_not_awaited()

    await ui.click("stories:folders:0")
    ui.store.list_for_user.assert_awaited_once_with(_OWNER)
    detail = f"stories:open:{folder.id}:0"
    assert folder.title in ui.buttons()[detail]
    assert "stories:create" in ui.buttons()
    await ui.click(detail)
    ui.store.get.assert_awaited_once_with(_OWNER, folder.id)
    assert ui.buttons()[earlier_key] == buttons[earlier_key]
    assert ui.buttons()[newer_key] == buttons[newer_key]
    assert f"stories:continue:{folder.id}" not in ui.buttons()
    ui.chat.service.ask.assert_not_awaited()


async def test_page_navigation_same_minute_and_deleted_page(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ui = Timeline(monkeypatch)
    a, b = _choice(0, status="preview_ready"), _choice(0, status="preview_ready")
    ui.history.list_ready_all.side_effect = [
        ReadingHistoryChoicePage((a, b), 1, 6, False),
        ReadingHistoryChoicePage((), 1, 6, False),
        ReadingHistoryChoicePage((), 0, 6, False),
    ]
    await ui.click("stories:page:1")
    ui.history.list_ready_all.assert_awaited_once_with(_OWNER, page=1, page_size=6)
    buttons = ui.buttons()
    assert buttons[f"tarot:history:open:{a.reading_id}"].startswith("№7")
    assert buttons[f"tarot:history:open:{b.reading_id}"].startswith("№8")
    assert "stories:page:0" in buttons and "stories:page:2" not in buttons
    assert "stories:all" in buttons and "stories:folders:0" not in buttons
    ui.chat.service.inspect.assert_not_awaited()
    await ui.click("stories:page:1")
    ui.history.list_ready_all.assert_awaited_with(_OWNER, page=0, page_size=6)
    assert list(ui.buttons()) == ["menu:home"]
    assert "истори" not in ui.chat.screen.await_args_list[-1].args[2].casefold()


async def test_stale_or_group_buttons_cannot_expose_metadata(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ui = Timeline(monkeypatch)
    await ui.click("stories:page:99999999999999999")
    await ui.click("stories:folders:-1")
    await ui.click("stories:page:1", chat_type="group")
    await ui.click("stories:folders:0", chat_type="group")
    foreign = CallbackQuery(
        id="cb",
        chat_instance="private",
        from_user=_USER.model_copy(update={"id": 101}),
        message=_message(),
        data="stories:folders:0",
    )
    await stories.story_folders(foreign, ui.chat.state, ui.chat.onboarding, ui.store)
    ui.chat.onboarding.current_user.return_value.privacy_status = "deleted"
    await ui.click("menu:readings")
    await ui.click("stories:folders:0")
    ui.chat.screen.assert_not_awaited()
    ui.history.list_ready_all.assert_not_awaited()
    ui.store.list_for_user.assert_not_awaited()


async def test_failed_counter_keeps_paid_readings_openable_and_checks_next_item(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ui = Timeline(monkeypatch)
    first, second = _choice(60), _choice(0)
    ui.history.list_ready_all.return_value = ReadingHistoryChoicePage((first, second), 0, 6, False)
    ui.chat.service.inspect.side_effect = [
        RuntimeError("unavailable"),
        ReadingFollowUpResultView(ReadingFollowUpStatus.READY, remaining_questions=3),
    ]
    await ui.click("menu:readings")
    buttons = ui.buttons()
    assert buttons[f"tarot:history:open:{first.reading_id}"].startswith("🔓")
    assert buttons[f"tarot:history:open:{second.reading_id}"].startswith("🟢")
    ui.chat.service.ask.assert_not_awaited()


async def test_folder_check_failure_drops_old_input_and_offers_folder(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ui = Timeline(monkeypatch)
    item = _choice(0)
    story = ReadingStoryView(uuid4(), "Тема", (item.reading_id,), _NOW, _NOW)
    ui.store.get.return_value = story
    ui.history.ready_metadata.return_value = (item,)
    await ui.chat.state.set_data({"reading_id": str(uuid4())})
    ui.chat.service.inspect.side_effect = RuntimeError("failed")
    callback = CallbackQuery(
        id="cb",
        chat_instance="chat",
        from_user=_USER,
        message=_message(),
        data=story_question_callback(story.id, item.reading_id),
    )
    await continue_story(
        callback, ui.chat.state, ui.chat.onboarding, ui.store, ui.history, ui.chat.service
    )
    assert not (await ui.chat.state.get_data()).get("reading_id")
    last = ui.chat.text.await_args_list[-1]
    assert "Не удалось проверить" in last.args[0]
    rows = last.kwargs["reply_markup"].inline_keyboard
    assert any(b.callback_data == f"stories:open:{story.id}:0" for row in rows for b in row)
    ui.chat.service.ask.assert_not_awaited()
