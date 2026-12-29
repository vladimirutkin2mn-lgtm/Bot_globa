"""Short-lived, explicit choice of source for a new reading. Never store its text here."""

from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

from aiogram.fsm.context import FSMContext
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, Message

from app.bot.reading_story_context import STORY_CONTINUATION_ID_KEY, continuation_story_id
from app.bot.scene_media import Scene
from app.bot.screen import show_screen
from app.bot.states import ReadingUpdateStates
from app.services.reading_followup import ReadingFollowUpResultView, ReadingFollowUpStatus

UPDATE_PREFIX = "rfu:new:"
UPDATE_SOURCE = "update_source"
UPDATE_MODE = "update_mode"
UPDATE_NONCE = "update_token"
UPDATE_DEADLINE = "update_until"
STALE_UPDATE = "Этот выбор уже не действует. Снова откройте нужный разбор."
NEW_SESSION_PROMPT = "Это новый отдельный разбор. Для полной версии нужен 1 сеанс."
STORY_NOTE = "Готовый разбор можно добавить к этой истории."
UPDATE_LIFETIME = timedelta(minutes=15)


def session_ended(current: ReadingFollowUpResultView) -> bool:
    return current.status is ReadingFollowUpStatus.EXPIRED or (
        current.status is ReadingFollowUpStatus.COMPLETED and current.remaining_questions == 0
    )


def update_source(data: dict[str, object]) -> UUID | None:
    raw, until = data.get(UPDATE_SOURCE), data.get(UPDATE_DEADLINE)
    if not isinstance(raw, str) or not isinstance(until, int):
        return None
    if datetime.now(UTC).timestamp() >= until:
        return None
    try:
        return UUID(raw)
    except ValueError:
        return None


def back_to_readings(story_id: UUID | None = None) -> InlineKeyboardMarkup:
    rows = [[InlineKeyboardButton(text="← К моим разборам", callback_data="menu:readings")]]
    if story_id is not None:
        rows.insert(
            0,
            [
                InlineKeyboardButton(
                    text="← Назад к истории", callback_data=f"stories:open:{story_id}:0"
                )
            ],
        )
    return InlineKeyboardMarkup(inline_keyboard=rows)


async def prepare_choice(
    state: FSMContext, reading_id: UUID, story_id: UUID | None, *, can_include: bool
) -> InlineKeyboardMarkup:
    token = uuid4().hex
    data: dict[str, object] = {
        UPDATE_SOURCE: str(reading_id),
        UPDATE_NONCE: token,
        UPDATE_DEADLINE: int((datetime.now(UTC) + UPDATE_LIFETIME).timestamp()),
        "can_include": can_include,
    }
    if story_id is not None:
        data[STORY_CONTINUATION_ID_KEY] = str(story_id)
    await state.set_data(data)
    await state.set_state(ReadingUpdateStates.choosing)
    rows = []
    if can_include:
        rows.append(
            [
                InlineKeyboardButton(
                    text="Учесть прошлый вопрос", callback_data=f"{UPDATE_PREFIX}with:{token}"
                )
            ]
        )
    rows.append(
        [
            InlineKeyboardButton(
                text="Начать без прошлого вопроса", callback_data=f"{UPDATE_PREFIX}fresh:{token}"
            )
        ]
    )
    return InlineKeyboardMarkup(inline_keyboard=rows + back_to_readings(story_id).inline_keyboard)


async def prompt_for_change(message: Message, state: FSMContext) -> None:
    """Restore only the selected intent, including after birth profile intake."""
    data = await state.get_data()
    source = update_source(data)
    story_id = continuation_story_id(data)
    await state.clear()
    topic, mode = data.get("topic"), data.get(UPDATE_MODE)
    if source is None or not isinstance(topic, str) or mode not in ("with", "fresh"):
        await message.answer(STALE_UPDATE, reply_markup=back_to_readings())
        return
    restored = {key: data[key] for key in (UPDATE_SOURCE, UPDATE_MODE, UPDATE_DEADLINE, "topic")}
    if story_id is not None:
        restored[STORY_CONTINUATION_ID_KEY] = str(story_id)
    await state.set_data(restored)
    await state.set_state(ReadingUpdateStates.waiting_for_change)
    question = (
        "Что изменилось? Напишите одним сообщением. Для этого разбора я учту ваш прошлый вопрос."
        if mode == "with"
        else "Опишите ситуацию и задайте вопрос одним сообщением. Прошлый вопрос не добавлю."
    )
    note = f" {STORY_NOTE}" if story_id is not None else ""
    await show_screen(
        message,
        Scene.QUESTION,
        f"{question}\n\n{NEW_SESSION_PROMPT}{note}",
        reply_markup=back_to_readings(story_id),
        state=state,
    )
