import pytest
from aiogram.types import InlineKeyboardMarkup

from app.bot import group_compatibility_handlers as compatibility
from app.bot import group_private_cjm
from app.bot.group_cjm_v3 import (
    _context_sign_keyboard,
    _precision_keyboard,
    compact_group_menu,
    quick_context_text,
)
from app.bot.group_duel_cjm import _party_back_cjm, duel_sign_state
from app.bot.group_viral_upgrade import QuickCompatibility
from app.domain.natal_chart import ZodiacSign
from app.domain.synastry import CompatibilityContext


def _callbacks(keyboard: InlineKeyboardMarkup) -> list[str]:
    return [
        button.callback_data
        for row in keyboard.inline_keyboard
        for button in row
        if button.callback_data is not None
    ]


def test_primary_group_menu_has_native_story_deck_and_both_sign_games() -> None:
    keyboard = compact_group_menu()
    buttons = [button for row in keyboard.inline_keyboard for button in row]

    assert all(len(row) == 1 for row in keyboard.inline_keyboard)
    assert all(button.web_app is None and button.url is None for button in buttons)
    assert [(button.text, button.callback_data) for button in buttons] == [
        ("🕰 Прошлая жизнь чата", "gl:start"),
        ("🃏 Колода чата", "gl:deck"),
        ("💞 Совместимость", "gcu:open"),
        ("⚔️ Астро-дуэль", "v:o:d"),
    ]
    assert all(len(value.encode("utf-8")) <= 64 for value in _callbacks(keyboard))


def test_context_survives_sign_callbacks_within_telegram_limit() -> None:
    pair = (2**52 - 1, 2**52 - 2)

    for context in CompatibilityContext:
        keyboard = _context_sign_keyboard(context, *pair, ("x", "x"), 0)
        callbacks = _callbacks(keyboard)
        assert callbacks
        prefix = f"g3:z:{compatibility._CONTEXT_CODES[context]}:"
        assert all(value.startswith(prefix) for value in callbacks)
        assert all(len(value.encode("utf-8")) <= 64 for value in callbacks)


def test_precision_retry_keeps_selected_context() -> None:
    keyboard = _precision_keyboard(
        "numa_bot",
        context=CompatibilityContext.TRAVEL,
        first_id=101,
        second_id=202,
        first_name="Аня",
        second_name="Миша",
    )

    callbacks = _callbacks(keyboard)
    assert "g3:r:t:2t.5m" in callbacks
    assert all(len(value.encode("utf-8")) <= 64 for value in callbacks)


def test_compatibility_private_cta_preserves_originating_scenario(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(group_private_cjm, "_PREVIOUS_PRECISION_KEYBOARD", _precision_keyboard)

    love = group_private_cjm._precision_keyboard_with_private(
        "numa_bot",
        context=CompatibilityContext.LOVE,
        first_id=101,
        second_id=202,
        first_name="Аня",
        second_name="Миша",
    )
    work = group_private_cjm._precision_keyboard_with_private(
        "numa_bot",
        context=CompatibilityContext.WORK,
        first_id=101,
        second_id=202,
        first_name="Аня",
        second_name="Миша",
    )

    love_callbacks = _callbacks(love)
    work_callbacks = _callbacks(work)
    assert love_callbacks[0] == "p108:private:compatibility:love"
    assert [(button.text, button.url) for row in work.inline_keyboard for button in row] == [
        ("Подготовить фразу", "https://t.me/numa_bot?start=work_phrase"),
        ("🪐 Создать карту", "https://t.me/numa_bot?start=game_compatibility_astro"),
        ("🔄 Посчитать точнее", None),
        ("← К играм", None),
    ]
    assert work_callbacks == ["g3:r:w:2t.5m", "group:party:menu"]
    assert all(len(value.encode("utf-8")) <= 64 for value in love_callbacks + work_callbacks)


def test_duel_without_profiles_starts_with_first_missing_sign() -> None:
    signs, slot = duel_sign_state(None, None)

    assert signs == ("x", "x")
    assert slot == 0


def test_duel_result_private_cta_opens_astro_not_tarot() -> None:
    keyboard = _party_back_cjm("numa_bot", "💞 Проверить совместимость")
    buttons = [button for row in keyboard.inline_keyboard for button in row]

    assert [(button.text, button.callback_data, button.url) for button in buttons] == [
        ("🪐 Разобрать дуэль лично", "p108:private:duel:astro", None),
        ("← К играм", "group:party:menu", None),
    ]
    assert all(len(value.encode("utf-8")) <= 64 for value in _callbacks(keyboard))


@pytest.mark.parametrize(
    ("context", "topic", "choices"),
    [
        (CompatibilityContext.LOVE, "❤️ Любовь", ("свидание", "сюрприз", "вместе")),
        (CompatibilityContext.FRIENDSHIP, "🤝 Дружба", ("друг", "выслушал", "решение")),
        (CompatibilityContext.WORK, "💼 Работа", ("свериться", "черновик", "готова")),
        (CompatibilityContext.TRAVEL, "✈️ Поездка", ("городе", "маршруту", "сворачивать")),
    ],
)
def test_quick_result_shows_one_common_score_and_an_optional_context_question(
    context: CompatibilityContext, topic: str, choices: tuple[str, ...]
) -> None:
    text = quick_context_text(
        context=context,
        first_name="Аня & Маша",
        second_name="<Миша>",
        first_sign=ZodiacSign.ARIES,
        second_sign=ZodiacSign.LIBRA,
        result=QuickCompatibility(overall=78, attraction=81, communication=76, long_term=77),
        card_name="Мир",
        card_theme="цель & <итог>",
    )

    assert "Аня &amp; Маша × &lt;Миша&gt;" in text
    assert "Овен × Весы" in text
    assert "Общий балл · <b>78%</b>" in text
    assert text.count("%") == 1
    assert "Балл по знакам один для всех тем." in text
    assert topic in text and "Быстрый режим" in text
    (question,) = [line for line in text.splitlines() if line.endswith("?")]
    assert all(word in question for word in choices)
    assert "Можно ответить про себя." in text
    assert "Мир" in text and "цель &amp; &lt;итог&gt;" in text
    assert "шиппинг" not in text.casefold()
