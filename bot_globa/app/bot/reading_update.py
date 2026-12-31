"""Short-lived, explicit choice of source for a new reading. Never store its text here."""

import logging
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

from aiogram.fsm.context import FSMContext
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, Message

from app.bot.horoscope_flow import HOROSCOPE_FLOW
from app.bot.persona_flows import MVP_READING_FLOWS
from app.bot.reading_story_context import STORY_CONTINUATION_ID_KEY, continuation_story_id
from app.bot.scene_media import Scene
from app.bot.screen import show_screen
from app.bot.states import ReadingUpdateStates
from app.services.reading_followup import ReadingFollowUpResultView, ReadingFollowUpStatus
from app.services.reading_history import ReadingHistoryService

logger = logging.getLogger(__name__)

UPDATE_PREFIX = "rfu:new:"
UPDATE_SOURCE = "update_source"
UPDATE_MODE = "update_mode"
UPDATE_NONCE = "update_token"
UPDATE_DEADLINE = "update_until"
STALE_UPDATE = "Этот выбор уже не действует. Снова откройте нужный разбор."
NEW_SESSION_PROMPT = "Это новый отдельный разбор. Для полной версии нужен 1 сеанс."
STORY_NOTE = "Готовый разбор можно добавить к этой истории."
UPDATE_LIFETIME = timedelta(minutes=15)
UPDATE_TIME_NOTE = (
    f"На выбор и ввод нового вопроса есть {UPDATE_LIFETIME // timedelta(minutes=1)} минут."
)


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


async def reread_button(
    history: ReadingHistoryService | None, user_id: UUID, reading_id: UUID
) -> InlineKeyboardButton | None:
    """Use the normal, owner-checked history route. No text or unlock action."""
    if history is None:
        return None
    try:
        rows = await history.ready_metadata(user_id, (reading_id,))
    except Exception:
        # Keep the ordinary history link if the optional shortcut is unavailable.
        logger.warning("reading_reread_metadata_unavailable")
        return None
    if len(rows) != 1 or rows[0].reading_id != reading_id or rows[0].status != "full_ready":
        return None
    for flow in (*MVP_READING_FLOWS, HOROSCOPE_FLOW):
        if flow.persona_code == rows[0].persona_code:
            return InlineKeyboardButton(
                text="Перечитать разбор",
                callback_data=f"{flow.namespace}:history:open:{reading_id}",
            )
    return None


def prepare_choice(
    reading_id: UUID,
    story_id: UUID | None,
    *,
    can_include: bool,
    reread: InlineKeyboardButton | None = None,
) -> tuple[dict[str, object], InlineKeyboardMarkup]:
    token = uuid4().hex
    data: dict[str, object] = {
        UPDATE_SOURCE: str(reading_id),
        UPDATE_NONCE: token,
        UPDATE_DEADLINE: int((datetime.now(UTC) + UPDATE_LIFETIME).timestamp()),
        "can_include": can_include,
    }
    if story_id is not None:
        data[STORY_CONTINUATION_ID_KEY] = str(story_id)
    rows = [[reread]] if reread is not None else []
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
    return data, InlineKeyboardMarkup(
        inline_keyboard=rows + back_to_readings(story_id).inline_keyboard
    )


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
    question = (
        "Что изменилось с тех пор и что вы хотите понять сейчас? Напишите одним сообщением. "
        "Учту ваш прошлый вопрос только для этого разбора."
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
    # A failed Telegram prompt must never turn the next message into a new reading.
    await state.set_data(restored)
    await state.set_state(ReadingUpdateStates.waiting_for_change)
