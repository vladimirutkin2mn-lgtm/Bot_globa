"""Small persistent resume token for horoscope entry points.

The FSM storage is PostgreSQL-backed in production, so a short non-sensitive intent code
survives worker restarts while the user completes global consent or the birth-profile
intake. The code is consumed once the original horoscope screen is restored.
"""

from dataclasses import dataclass
from types import MappingProxyType
from uuid import UUID

from aiogram.fsm.context import FSMContext
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, Message

from app.bot import horoscope_flow as flow
from app.bot.reading_story_context import STORY_CONTINUATION_ID_KEY, continuation_story_id
from app.bot.reading_story_keyboards import story_continuation_cancel_keyboard
from app.bot.reading_update import prompt_for_change
from app.bot.scene_media import Scene
from app.bot.screen import show_screen
from app.bot.states import HoroscopeStates

PENDING_HOROSCOPE_INTENT_KEY = "horoscope_pending_intent"
_STORY_INTENT = "story"
UPDATE_INTENT = "reading_update"
DAY_FORECAST_INTENT = "day_forecast"

PERSONAL_DAILY_PROMPT = (
    "✨ Сегодня для вас\n\n"
    "Выберите, на что посмотреть в первую очередь. Можно взять готовую тему или задать свой "
    "вопрос — не нужно формулировать его «правильно»."
)
PERSONAL_DAILY_FOCUS_QUESTIONS = MappingProxyType(
    {
        "love": "Что сегодня особенно важно учитывать в отношениях?",
        "work": "Что сегодня особенно важно учитывать в работе?",
        "money": "Что сегодня особенно важно учитывать в деньгах и финансовых решениях?",
        "general": "Что сегодня особенно важно учитывать в течение дня?",
    }
)


@dataclass(frozen=True, slots=True)
class HoroscopeIntent:
    topic: str
    prompt: str


_INTENTS = {
    DAY_FORECAST_INTENT: HoroscopeIntent(
        topic="day_forecast",
        prompt=PERSONAL_DAILY_PROMPT,
    )
}


def personal_daily_keyboard() -> InlineKeyboardMarkup:
    """Offer useful one-tap day focuses while keeping free-form input available."""

    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="❤️ Отношения", callback_data=flow.callback("day", "focus", "love")
                ),
                InlineKeyboardButton(
                    text="💼 Работа", callback_data=flow.callback("day", "focus", "work")
                ),
            ],
            [
                InlineKeyboardButton(
                    text="💰 Деньги", callback_data=flow.callback("day", "focus", "money")
                ),
                InlineKeyboardButton(
                    text="🧭 Общее", callback_data=flow.callback("day", "focus", "general")
                ),
            ],
            [
                InlineKeyboardButton(
                    text="✍️ Свой вопрос", callback_data=flow.callback("day", "custom")
                )
            ],
            [InlineKeyboardButton(text="← В главное меню", callback_data=flow.callback("menu"))],
        ]
    )


def pending_horoscope_intent(data: dict[str, object]) -> HoroscopeIntent | None:
    """Resolve only allow-listed intent codes stored in FSM data."""

    code = data.get(PENDING_HOROSCOPE_INTENT_KEY)
    if not isinstance(code, str):
        return None
    return _INTENTS.get(code)


async def remember_horoscope_intent(state: FSMContext, code: str) -> None:
    """Persist a non-sensitive entry intent without disturbing the current FSM state."""

    if code not in _INTENTS:
        raise ValueError("unsupported horoscope intent")
    await state.update_data({PENDING_HOROSCOPE_INTENT_KEY: code})


async def remember_story_intent(state: FSMContext, story_id: UUID, topic: str) -> None:
    """Carry only a verified story ID and scope through the profile intake."""
    if topic not in flow.HOROSCOPE_TOPIC_LABELS:
        raise ValueError("unsupported story horoscope topic")
    await state.set_data(
        {
            PENDING_HOROSCOPE_INTENT_KEY: _STORY_INTENT,
            STORY_CONTINUATION_ID_KEY: str(story_id),
            "topic": topic,
        }
    )


async def resume_horoscope_intent(message: Message, state: FSMContext) -> bool:
    """Consume a pending intent and restore the exact horoscope question screen."""

    data = await state.get_data()
    if data.get(PENDING_HOROSCOPE_INTENT_KEY) == UPDATE_INTENT:
        await prompt_for_change(message, state)
        return True
    if data.get(PENDING_HOROSCOPE_INTENT_KEY) == _STORY_INTENT:
        story_id = continuation_story_id(data)
        topic = data.get("topic")
        if (
            story_id is None
            or not isinstance(topic, str)
            or topic not in flow.HOROSCOPE_TOPIC_LABELS
        ):
            return False
        await state.clear()
        await state.update_data({STORY_CONTINUATION_ID_KEY: str(story_id), "topic": topic})
        await state.set_state(HoroscopeStates.waiting_for_question)
        await show_screen(
            message,
            Scene.QUESTION,
            f"Продолжаем историю · {flow.HOROSCOPE_TOPIC_LABELS[topic]}\n\n"
            "Что изменилось с прошлого разбора? Напишите одним сообщением.\n\n"
            "Это новый отдельный разбор. Если понадобится полный доступ, он расходуется отдельно.",
            reply_markup=story_continuation_cancel_keyboard(story_id),
            state=state,
        )
        return True
    intent = pending_horoscope_intent(data)
    if intent is None:
        return False
    await state.clear()
    await state.update_data(topic=intent.topic)
    await state.set_state(HoroscopeStates.waiting_for_question)
    await show_screen(
        message,
        Scene.QUESTION,
        intent.prompt,
        reply_markup=(
            personal_daily_keyboard()
            if intent.topic == DAY_FORECAST_INTENT
            else flow.HOROSCOPE_FLOW.question_keyboard()
        ),
        state=state,
    )
    return True
