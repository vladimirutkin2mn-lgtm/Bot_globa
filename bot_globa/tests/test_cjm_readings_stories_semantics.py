from aiogram.types import InlineKeyboardMarkup

from app.bot.keyboards import main_menu_keyboard
from app.bot.persona_flow import ADD_TO_STORY_BUTTON
from app.bot.persona_flows import LOVE_ORACLE_FLOW
from app.bot.reading_renderer import render_full
from app.bot.reading_story_keyboards import story_all_readings_keyboard
from app.bot.reading_update import NEW_SESSION_PROMPT, STORY_NOTE
from tests.test_persona_telegram import _outcome


def _labels(keyboard: InlineKeyboardMarkup) -> list[str]:
    return [button.text for row in keyboard.inline_keyboard for button in row]


def test_primary_history_object_is_a_reading_and_story_is_an_optional_group() -> None:
    assert "📚 Мои разборы" in _labels(main_menu_keyboard())
    assert ADD_TO_STORY_BUTTON == "＋ Добавить к истории"
    assert "← К моим разборам" in _labels(story_all_readings_keyboard())
    assert "🌙 Внутренний разбор" in _labels(story_all_readings_keyboard())


def test_full_result_and_new_story_session_use_the_same_semantics() -> None:
    rendered = render_full(_outcome(with_symbols=False), LOVE_ORACLE_FLOW.copy)
    assert "Разбор сохранён в разделе «Мои разборы»" in rendered[-1]
    assert "новый отдельный разбор" in NEW_SESSION_PROMPT
    assert "добавить к этой истории" in STORY_NOTE
    assert "память используется" not in NEW_SESSION_PROMPT.casefold()
