"""A private, stateless exercise after the quick work compatibility game."""

from aiogram import F, Router
from aiogram.enums import ChatType
from aiogram.filters import CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
    TelegramObject,
    Update,
)

from app.bot.game_entry_events import track_phrase_open
from app.bot.scene_media import Scene
from app.bot.screen import show_screen
from app.providers.analytics import AnalyticsClient

router = Router(name="work-phrase")
PAYLOAD = "work_phrase"
PREFIX = f"{PAYLOAD}:"
ASK = f"{PREFIX}ask"
HOME = f"{PREFIX}home"
_AGAIN = f"{PREFIX}again"
_DAY = f"{PREFIX}day"
_EVENING = f"{PREFIX}evening"
_ENDINGS = {
    _DAY: "мы ненадолго сверяемся в середине дня",
    _EVENING: "я показываю готовую часть вечером",
}
_OPENING = "Мне легче работать, когда"
INVITATION = f"\n\nЗакончите фразу каждый по-своему в личном чате с Numa.\n<b>«{_OPENING}…»</b>"
_PRIVACY = "Numa не отправит ваш ответ в группу."
BUSY = "Сначала завершите текущий шаг или отмените его. Затем откройте фразу снова."


def is_work_phrase_action(event: TelegramObject) -> bool:
    """Identify the private handoff before ordinary navigation leaves an intake."""
    if isinstance(event, CallbackQuery):
        # An inaccessible callback can resolve to a user's private FSM as well.
        return (event.data or "").startswith(PREFIX)
    if not isinstance(event, Message) or event.chat.type != ChatType.PRIVATE:
        return False
    text = event.text or event.caption or ""
    if not text.lstrip().startswith("/start"):
        return False
    parts = text.split(maxsplit=1)
    return (
        len(parts) == 2 and parts[0].partition("@")[0] == "/start" and parts[1].startswith(PAYLOAD)
    )


def _button(label: str, action: str) -> list[InlineKeyboardButton]:
    return [InlineKeyboardButton(text=label, callback_data=action)]


async def _show(message: Message, state: FSMContext, action: str = _AGAIN) -> None:
    ask = _button("Задать свой вопрос", ASK)
    home = _button("← В главное меню", HOME)
    if action == _AGAIN:
        text = (
            f"<b>{_OPENING}…</b>\n\nВыберите фразу, которая вам ближе.\n\n"
            f"1. «…{_ENDINGS[_DAY]}»\n2. «…{_ENDINGS[_EVENING]}»"
        )
        rows = [_button("Свериться днём", _DAY), _button("Показать вечером", _EVENING), ask, home]
    else:
        text = (
            f"<b>Ваша фраза</b>\n\n«{_OPENING} {_ENDINGS[action]}.»\n\n"
            "Вы сами решаете, говорить ли это коллеге. Если хотите обсудить ситуацию с Numa, "
            "нажмите „Задать свой вопрос“."
        )
        rows = [ask, _button("← Другой вариант", _AGAIN), home]
    await show_screen(
        message,
        Scene.QUESTION,
        f"{text}\n\n{_PRIVACY}",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
        state=state,
    )


@router.message(F.text, CommandStart(deep_link=True, magic=F.args == PAYLOAD))
async def enter(
    message: Message,
    state: FSMContext,
    analytics: AnalyticsClient,
    event_update: Update | None = None,
) -> None:
    await _show(message, state)
    await track_phrase_open(analytics, event_update)


@router.callback_query(F.data.in_({_DAY, _EVENING, _AGAIN}))
async def choose(callback: CallbackQuery, state: FSMContext) -> None:
    await callback.answer()
    if isinstance(callback.message, Message) and callback.data:
        await _show(callback.message, state, callback.data)
