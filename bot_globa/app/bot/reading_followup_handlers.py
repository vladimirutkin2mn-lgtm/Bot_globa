"""Persona-neutral router for follow-ups inside a paid reading session.

The session is addressed by `reading_id`, so this router is registered once rather than
per persona: which use case produced the reading does not change how a follow-up is
asked, answered or fenced.
"""

import logging
from uuid import UUID

from aiogram import F, Router
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from app.bot.keyboards import main_menu_keyboard
from app.bot.persona_flow import FOLLOWUP_NAMESPACE, MENU_BUTTON, NOT_ONBOARDED
from app.bot.reading_story_context import STORY_CONTINUATION_ID_KEY, continuation_story_id
from app.bot.safety_intake import SafetyIntake, state_name
from app.bot.scene_media import Scene
from app.bot.screen import send_artifact, show_screen, show_thinking
from app.bot.states import ReadingFollowUpStates
from app.bot.typography import quote
from app.config import Settings
from app.services.onboarding import OnboardingService
from app.services.reading_followup import (
    ReadingFollowUpResultView,
    ReadingFollowUpService,
    ReadingFollowUpStatus,
)

logger = logging.getLogger(__name__)

QUESTION_LIMIT = 1000

PROMPT = (
    "Задайте уточняющий вопрос по этому разбору. Сеанс действует 24 часа после полного "
    "разбора, дополнительные списания не нужны.\n\nОсталось вопросов в сеансе: {remaining}."
)
NOT_ELIGIBLE = "Сеанс с уточнениями доступен только для оплаченного полного разбора."
SESSION_EXHAUSTED = "Сеанс завершён: 3 уточняющих вопроса уже использованы."
SESSION_EXPIRED = (
    "24 часа для уточняющих вопросов уже прошли. Сам полный разбор остаётся доступен "
    "в «Моих историях». Для новой ситуации можно начать новый разбор."
)
PROCESSING = "Вопрос уже обрабатывается. Откройте разбор немного позже."
WORKING = "Собираю ответ по разбору…"
INVALID = "Нужен обычный текстовый вопрос до 1000 символов."
FAILED = "Не удалось подготовить ответ. Попытка не потрачена — можно спросить ещё раз."
CORRUPTED = "Сохранённый ответ повреждён и не может быть показан."
UNAVAILABLE = "Разбор недоступен. Откройте его из истории."
ANSWER_TITLE = "Ответ в сеансе"
LIMITATIONS_TITLE = "Границы ответа:"
RETRY_BUTTON = "Спросить ещё раз"
SUBSCRIPTION_PROMO_BUTTON = "🌙 Numa Plus — для регулярных разборов"
SUBSCRIPTION_PROMO_CALLBACK = "credits:buy:subscription_monthly"
SUBSCRIPTION_PROMO_TEXT = (
    "Если вы возвращаетесь к разборам регулярно, можно посмотреть Numa Plus. "
    "Точные условия будут показаны до оплаты."
)


def followup_safety_intake() -> SafetyIntake:
    """A follow-up question is user-authored text and must be classified like any other."""
    return SafetyIntake(
        persona_code="reading_followup",
        question_state=state_name(ReadingFollowUpStates.waiting_for_question),
        handoff_keyboard=_handoff_keyboard,
    )


def create_reading_followup_router() -> Router:
    handlers = ReadingFollowUpHandlers()
    router = Router(name=FOLLOWUP_NAMESPACE)
    router.message.register(handlers.receive_question, ReadingFollowUpStates.waiting_for_question)
    router.callback_query.register(
        handlers.start,
        F.data.startswith(f"{FOLLOWUP_NAMESPACE}:ask:"),
    )
    router.callback_query.register(
        handlers.cancel,
        F.data == f"{FOLLOWUP_NAMESPACE}:cancel",
    )
    return router


class ReadingFollowUpHandlers:
    """Keep one paid reading open for up to three follow-ups during 24 hours."""

    async def start(
        self,
        callback: CallbackQuery,
        state: FSMContext,
        onboarding: OnboardingService,
        reading_followups: ReadingFollowUpService,
    ) -> None:
        await callback.answer()
        if not isinstance(callback.message, Message):
            return
        user = await onboarding.current_user(callback.from_user.id)
        if user is None:
            await state.clear()
            await callback.message.answer(NOT_ONBOARDED)
            return
        reading_id = _reading_id(callback.data)
        if reading_id is None:
            await callback.message.answer(UNAVAILABLE, reply_markup=main_menu_keyboard())
            return
        current = await reading_followups.inspect(reading_id, user.id)
        if current.status is ReadingFollowUpStatus.EXPIRED:
            await show_screen(
                callback.message,
                Scene.FOLLOW_UP_ALREADY_USED,
                SESSION_EXPIRED,
                reply_markup=main_menu_keyboard(),
                state=state,
            )
            return
        if current.status is ReadingFollowUpStatus.COMPLETED and current.remaining_questions <= 0:
            await show_screen(
                callback.message,
                Scene.FOLLOW_UP_ALREADY_USED,
                SESSION_EXHAUSTED,
                reply_markup=main_menu_keyboard(),
                state=state,
            )
            return
        if current.status is ReadingFollowUpStatus.NOT_ELIGIBLE:
            await show_screen(
                callback.message,
                Scene.FOLLOW_UP_ALREADY_USED,
                NOT_ELIGIBLE,
                reply_markup=main_menu_keyboard(),
                state=state,
            )
            return
        if current.status is ReadingFollowUpStatus.PROCESSING:
            await show_screen(
                callback.message,
                Scene.FOLLOW_UP_GENERATING,
                PROCESSING,
                reply_markup=main_menu_keyboard(),
                state=state,
            )
            return
        if (
            current.status is ReadingFollowUpStatus.CORRUPTED_HISTORY
            and current.remaining_questions <= 0
        ):
            await show_screen(
                callback.message,
                Scene.FOLLOW_UP_FAILED,
                CORRUPTED,
                reply_markup=main_menu_keyboard(),
                state=state,
            )
            return
        await state.set_state(ReadingFollowUpStates.waiting_for_question)
        await state.update_data(reading_id=str(reading_id))
        await show_screen(
            callback.message,
            Scene.FOLLOW_UP_QUESTION,
            PROMPT.format(remaining=current.remaining_questions),
            reply_markup=_cancel_keyboard(),
            state=state,
        )

    async def cancel(self, callback: CallbackQuery, state: FSMContext) -> None:
        await callback.answer()
        await state.clear()
        if isinstance(callback.message, Message):
            await show_screen(
                callback.message,
                Scene.MAIN_MENU,
                (
                    "Сеанс приостановлен. Вернуться к нему можно из полного разбора "
                    "в течение 24 часов."
                ),
                reply_markup=main_menu_keyboard(),
                state=state,
            )

    async def receive_question(
        self,
        message: Message,
        state: FSMContext,
        onboarding: OnboardingService,
        reading_followups: ReadingFollowUpService,
        billing_settings: Settings,
    ) -> None:
        if message.from_user is None:
            return
        data = await state.get_data()
        story_id = continuation_story_id(data)
        question = _bounded_text(message)
        if question is None:
            await show_screen(
                message,
                Scene.FOLLOW_UP_QUESTION,
                INVALID,
                reply_markup=_cancel_keyboard(story_id),
                state=state,
            )
            return
        reading_id = _stored_reading_id(data.get("reading_id"))
        user = await onboarding.current_user(message.from_user.id)
        if reading_id is None or user is None:
            await state.clear()
            await message.answer(UNAVAILABLE, reply_markup=main_menu_keyboard())
            return
        await state.clear()
        await show_screen(message, Scene.FOLLOW_UP_GENERATING, WORKING, state=state)
        await show_thinking(message)
        outcome = await reading_followups.ask(reading_id, user.id, question)
        if outcome.status is ReadingFollowUpStatus.SUPERSEDED:
            # A newer attempt owns the screen and the answer.
            return
        if outcome.status is ReadingFollowUpStatus.COMPLETED:
            await _send(
                message,
                state,
                outcome,
                subscriptions_enabled=billing_settings.subscriptions_enabled,
                story_id=story_id,
            )
            return
        if outcome.status is ReadingFollowUpStatus.EXPIRED:
            await show_screen(
                message,
                Scene.FOLLOW_UP_ALREADY_USED,
                SESSION_EXPIRED,
                reply_markup=_return_keyboard(story_id),
                state=state,
            )
            return
        if outcome.status is ReadingFollowUpStatus.INVALID_QUESTION:
            await state.set_state(ReadingFollowUpStates.waiting_for_question)
            restored: dict[str, str] = {"reading_id": str(reading_id)}
            if story_id is not None:
                restored[STORY_CONTINUATION_ID_KEY] = str(story_id)
            await state.update_data(restored)
            await show_screen(
                message,
                Scene.FOLLOW_UP_QUESTION,
                INVALID,
                reply_markup=_cancel_keyboard(story_id),
                state=state,
            )
            return
        if outcome.status is ReadingFollowUpStatus.PROCESSING:
            await show_screen(
                message,
                Scene.FOLLOW_UP_GENERATING,
                PROCESSING,
                reply_markup=_return_keyboard(story_id),
                state=state,
            )
            return
        if outcome.status is ReadingFollowUpStatus.NOT_ELIGIBLE:
            await show_screen(
                message,
                Scene.FOLLOW_UP_ALREADY_USED,
                NOT_ELIGIBLE,
                reply_markup=_return_keyboard(story_id),
                state=state,
            )
            return
        await show_screen(
            message,
            Scene.FOLLOW_UP_FAILED,
            FAILED,
            reply_markup=_retry_keyboard(reading_id, story_id),
            state=state,
        )
        logger.info(
            "reading_followup_not_delivered reading_id=%s status=%s failure_code=%s",
            reading_id,
            outcome.status.value,
            outcome.failure_code,
        )


async def _send(
    message: Message,
    state: FSMContext,
    outcome: ReadingFollowUpResultView,
    *,
    subscriptions_enabled: bool,
    story_id: UUID | None = None,
) -> None:
    view = outcome.view
    if view is None:
        await message.answer(CORRUPTED, reply_markup=_return_keyboard(story_id))
        return
    sections = [f"<b>{ANSWER_TITLE}:</b> {quote(view.question)}", quote(view.answer)]
    if view.limitations:
        sections.append(
            f"<b>{LIMITATIONS_TITLE}</b>\n" + "\n".join(f"• {quote(v)}" for v in view.limitations)
        )
    if outcome.remaining_questions > 0:
        sections.append(f"Осталось уточняющих вопросов: {outcome.remaining_questions}.")
    else:
        sections.append("Сеанс завершён: все 3 уточняющих вопроса использованы.")
    if subscriptions_enabled:
        sections.append(SUBSCRIPTION_PROMO_TEXT)
    await send_artifact(
        message,
        Scene.FOLLOW_UP_RESULT,
        "\n\n".join(sections),
        reply_markup=_followup_result_keyboard(
            view.reading_id,
            outcome.remaining_questions,
            subscriptions_enabled=subscriptions_enabled,
            story_id=story_id,
        ),
        state=state,
    )


def _handoff_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text=MENU_BUTTON, callback_data="report:menu")]]
    )


def _cancel_keyboard(story_id: UUID | None = None) -> InlineKeyboardMarkup:
    if story_id is not None:
        return InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    InlineKeyboardButton(
                        text="← Назад к истории",
                        callback_data=f"stories:open:{story_id}:0",
                    )
                ]
            ]
        )
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="Отмена",
                    callback_data=f"{FOLLOWUP_NAMESPACE}:cancel",
                )
            ]
        ]
    )


def _followup_result_keyboard(
    reading_id: UUID,
    remaining: int,
    *,
    subscriptions_enabled: bool,
    story_id: UUID | None = None,
) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    if remaining > 0:
        callback = (
            f"stories:continue:{story_id}"
            if story_id is not None
            else f"{FOLLOWUP_NAMESPACE}:ask:{reading_id}"
        )
        rows.append(
            [
                InlineKeyboardButton(
                    text=f"Ещё вопрос · осталось {remaining}",
                    callback_data=callback,
                )
            ]
        )
    if story_id is not None:
        rows.append(
            [
                InlineKeyboardButton(
                    text="← Назад к истории",
                    callback_data=f"stories:open:{story_id}:0",
                )
            ]
        )
    if subscriptions_enabled:
        rows.append(
            [
                InlineKeyboardButton(
                    text=SUBSCRIPTION_PROMO_BUTTON,
                    callback_data=SUBSCRIPTION_PROMO_CALLBACK,
                )
            ]
        )
    rows.append([InlineKeyboardButton(text=MENU_BUTTON, callback_data="report:menu")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _return_keyboard(story_id: UUID | None) -> InlineKeyboardMarkup:
    if story_id is None:
        return main_menu_keyboard()
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="← Назад к истории",
                    callback_data=f"stories:open:{story_id}:0",
                )
            ],
            [InlineKeyboardButton(text=MENU_BUTTON, callback_data="report:menu")],
        ]
    )


def _retry_keyboard(reading_id: UUID, story_id: UUID | None = None) -> InlineKeyboardMarkup:
    callback = (
        f"stories:continue:{story_id}"
        if story_id is not None
        else f"{FOLLOWUP_NAMESPACE}:ask:{reading_id}"
    )
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text=RETRY_BUTTON, callback_data=callback)],
            [InlineKeyboardButton(text=MENU_BUTTON, callback_data="report:menu")],
        ]
    )


def _reading_id(data: str | None) -> UUID | None:
    return _stored_reading_id((data or "").removeprefix(f"{FOLLOWUP_NAMESPACE}:ask:"))


def _stored_reading_id(value: object) -> UUID | None:
    if not isinstance(value, str):
        return None
    try:
        return UUID(value)
    except ValueError:
        return None


def _bounded_text(message: Message) -> str | None:
    if message.text is None:
        return None
    value = message.text.strip()
    if not value or len(value) > QUESTION_LIMIT:
        return None
    return value
