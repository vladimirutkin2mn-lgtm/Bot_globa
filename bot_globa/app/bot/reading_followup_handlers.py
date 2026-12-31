"""Persona-neutral router for follow-ups inside a paid reading session.

The session is addressed by `reading_id`, so this router is registered once rather than
per persona: which use case produced the reading does not change how a follow-up is
asked, answered or fenced.
"""

import logging
from base64 import urlsafe_b64decode, urlsafe_b64encode
from binascii import Error as Base64Error
from datetime import UTC, datetime
from uuid import UUID, uuid4

from aiogram import F, Router
from aiogram.enums import ChatType
from aiogram.exceptions import TelegramAPIError
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from app.bot.consent import request_consent
from app.bot.keyboards import main_menu_keyboard
from app.bot.love_intake import (
    BOUNDARY_HINT,
)
from app.bot.persona_flow import FOLLOWUP_NAMESPACE, MENU_BUTTON, NOT_ONBOARDED
from app.bot.reading_continuation_input import (
    SMALL_TALK,
    WITHOUT_CONTEXT,
    answer_continuation_hint,
    asks_remaining,
    continuation_hint,
)
from app.bot.reading_renderer import chunk_sections
from app.bot.reading_return import mark_reading_displayed
from app.bot.reading_session import CONTINUE_BUTTON, REPLAY_OR_NEW, session_deadline
from app.bot.reading_story_context import (
    STORY_CONTINUATION_ID_KEY,
    continuation_story_id,
    story_question_callback,
)
from app.bot.reading_update import (
    UPDATE_SOURCE,
    UPDATE_TIME_NOTE,
    back_to_readings,
    prepare_choice,
    reread_button,
    session_ended,
)
from app.bot.safety_intake import SafetyIntake, state_name
from app.bot.scene_media import Scene
from app.bot.screen import send_artifact, show_screen, show_thinking
from app.bot.states import ReadingFollowUpStates, ReadingUpdateStates
from app.bot.typography import quote
from app.config import Settings
from app.services.onboarding import OnboardingService
from app.services.reading_followup import (
    ReadingFollowUpResultView,
    ReadingFollowUpService,
    ReadingFollowUpStatus,
    ReadingFollowUpView,
)
from app.services.reading_history import ReadingHistoryService
from app.services.reading_service import ReadingService
from app.services.reading_session import inspect_for_display

logger = logging.getLogger(__name__)

QUESTION_LIMIT = 1000
CANCEL_PREFIX = f"{FOLLOWUP_NAMESPACE}:cancel"
CONTEXT_PREFIX = f"{FOLLOWUP_NAMESPACE}:context:"
CHANGED = "Сеанс изменился. Откройте разбор снова. Вопрос не потрачен."
WITHOUT_DIALOGUE = (
    "Сейчас отвечу только по разбору. Чтобы я учла прошлые вопросы и ответы этого сеанса, "
    "нажмите «Учесть диалог»."
)
WITH_DIALOGUE = (
    "Только для этого ответа учту предыдущие уточнения и ответы из этого сеанса. "
    "В долговременную память они не попадут."
)
REPLAY_PREFIX = f"{FOLLOWUP_NAMESPACE}:show:"
REPLAY_UNAVAILABLE = "Этот ответ уже недоступен. Откройте полный разбор заново."
DELIVERY_FAILED = (
    "Ответ сохранён, но его не удалось отправить целиком. "
    "Можно открыть его снова без списания и расхода вопроса, пока это последний ответ в сеансе."
)

PROMPT = (
    "Что изменилось или что хотите уточнить? Напишите одним сообщением.\n\n"
    "Осталось вопросов — {remaining}. {terms}"
)
LOVE_PROMPT = (
    "Что произошло после разбора или что хочется уточнить? Напишите одним сообщением.\n\n"
    "Например, «В этот раз он сам предложил встречу. Что это меняет?» "
    "Перескажите событие своими словами, без имён и контактов.\n\n"
    "Осталось вопросов — {remaining}. {terms}"
)
NOT_ELIGIBLE = "Сеанс с уточнениями доступен только для оплаченного полного разбора."
SESSION_EXHAUSTED = "Вы использовали все 3 уточнения. Полный разбор можно перечитать без списания."
SESSION_EXPIRED = (
    "24 часа для уточняющих вопросов уже прошли. Сам полный разбор остаётся доступен "
    "в «Моих разборах» без повторного списания."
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
    router.callback_query.register(handlers.toggle_context, F.data.startswith(CONTEXT_PREFIX))
    router.callback_query.register(
        handlers.replay,
        F.data.startswith(REPLAY_PREFIX),
    )
    router.callback_query.register(
        handlers.cancel,
        F.data.startswith(CANCEL_PREFIX),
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
        reading_service: ReadingService | None = None,
        privacy_retention_days: int = 30,
        reading_history: ReadingHistoryService | None = None,
    ) -> None:
        await callback.answer()
        if (
            not isinstance(callback.message, Message)
            or callback.message.chat.type != ChatType.PRIVATE
            or callback.message.chat.id != callback.from_user.id
        ):
            return
        user = await onboarding.current_user(callback.from_user.id)
        if user is None or user.privacy_status != "active":
            await state.clear()
            await callback.message.answer(NOT_ONBOARDED)
            return
        reading_id = _reading_id(callback.data)
        if reading_id is None:
            await state.clear()
            await callback.message.answer(UNAVAILABLE, reply_markup=main_menu_keyboard())
            return
        # Even a failed check must not leave another reading waiting for a question.
        await state.clear()
        current = await inspect_for_display(reading_followups, reading_id, user.id)
        if current is None:
            await callback.message.answer(
                "Не удалось проверить уточнения. Попробуйте ещё раз. Вопрос не потрачен.",
                reply_markup=_retry_keyboard(reading_id, label="Проверить уточнения"),
            )
            return
        if current.status is ReadingFollowUpStatus.NOT_ELIGIBLE:
            await callback.message.answer(NOT_ELIGIBLE, reply_markup=main_menu_keyboard())
            return
        if session_ended(current):
            await offer_new_reading(
                callback.message,
                state,
                reading_id,
                current,
                user.id,
                reading_service,
                reading_history=reading_history,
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
        if not await onboarding.analysis_allowed(callback.from_user.id):
            await request_consent(callback.message, state, privacy_retention_days)
            return
        await show_followup_question(callback.message, state, reading_id, current)

    async def toggle_context(
        self,
        callback: CallbackQuery,
        state: FSMContext,
        onboarding: OnboardingService,
        reading_followups: ReadingFollowUpService,
        reading_service: ReadingService | None = None,
        reading_history: ReadingHistoryService | None = None,
    ) -> None:
        message = callback.message
        data = await state.get_data()
        reading_id = _stored_reading_id(data.get("reading_id"))
        if (
            not isinstance(message, Message)
            or message.chat.type != ChatType.PRIVATE
            or message.chat.id != callback.from_user.id
            or await state.get_state() != ReadingFollowUpStates.waiting_for_question.state
            or reading_id is None
            or data.get("context_action") != callback.data
        ):
            await callback.answer("Откройте актуальный вопрос.", show_alert=True)
            return
        await callback.answer()
        user = await onboarding.current_user(callback.from_user.id)
        if user is None or user.privacy_status != "active":
            await state.clear()
            await message.answer(UNAVAILABLE)
            return
        current = await reading_followups.inspect(reading_id, user.id)
        story_id = continuation_story_id(data)
        if session_ended(current):
            await offer_new_reading(
                message,
                state,
                reading_id,
                current,
                user.id,
                reading_service,
                reading_history=reading_history,
                story_id=story_id,
            )
            return
        if (
            current.status is not ReadingFollowUpStatus.COMPLETED
            or current.view is None
            or current.view.reading_id != reading_id
            or current.view.safety_high_risk
            or current.view.completed_at != _expected_time(data)
            or current.remaining_questions <= 0
        ):
            await state.clear()
            await message.answer(
                CHANGED,
                reply_markup=_return_keyboard(story_id),
            )
            return
        await show_followup_question(
            message,
            state,
            reading_id,
            current,
            story_id=story_id,
            include=data.get("include_session_context") is not True,
        )

    async def replay(
        self,
        callback: CallbackQuery,
        state: FSMContext,
        onboarding: OnboardingService,
        reading_followups: ReadingFollowUpService,
    ) -> None:
        await callback.answer()
        message = callback.message
        if (
            not isinstance(message, Message)
            or message.chat.type != ChatType.PRIVATE
            or message.chat.id != callback.from_user.id
        ):
            return
        target = _replay_target(callback.data)
        user = await onboarding.current_user(callback.from_user.id)
        if target is None or user is None or user.privacy_status != "active":
            await message.answer(REPLAY_UNAVAILABLE)
            return
        reading_id, story_id = target
        # Retry only the original versioned button. Never substitute a newer answer.
        current = await inspect_for_display(reading_followups, reading_id, user.id)
        if current is None:
            await message.answer(
                "Не удалось проверить доступ к ответу. Нажмите ту же кнопку ещё раз."
            )
            return
        if (
            current.status is not ReadingFollowUpStatus.COMPLETED
            or current.view is None
            or _replay_callback(current.view, story_id) != callback.data
        ):
            await message.answer(REPLAY_UNAVAILABLE)
            return
        active_state = await state.get_state()
        if active_state is not None:
            data = await state.get_data()
            same_prompt = (
                active_state == ReadingFollowUpStates.waiting_for_question.state
                and _stored_reading_id(data.get("reading_id")) == reading_id
            ) or (
                active_state == ReadingUpdateStates.choosing.state
                # The 15-minute limit applies to starting a new reading only.
                and data.get(UPDATE_SOURCE) == str(reading_id)
            )
            if not same_prompt:
                await message.answer("Сначала завершите текущий шаг или отмените его.")
                return
            await state.clear()
        await _send(message, state, current, subscriptions_enabled=False, story_id=story_id)

    async def cancel(
        self,
        callback: CallbackQuery,
        state: FSMContext,
        onboarding: OnboardingService,
        reading_followups: ReadingFollowUpService,
        reading_history: ReadingHistoryService | None = None,
    ) -> None:
        message = callback.message
        data = await state.get_data()
        reading_id = _stored_reading_id(data.get("reading_id"))
        if (
            not isinstance(message, Message)
            or message.chat.type != ChatType.PRIVATE
            or message.chat.id != callback.from_user.id
            or await state.get_state() != ReadingFollowUpStates.waiting_for_question.state
            or reading_id is None
            or not callback.data
            or callback.data != data.get("cancel_action")
        ):
            await callback.answer("Эта кнопка устарела. Текущий шаг не изменился.", show_alert=True)
            return
        await callback.answer()
        await state.clear()
        user = await onboarding.current_user(callback.from_user.id)
        if user is None or user.privacy_status != "active":
            await message.answer(UNAVAILABLE)
            return
        current = await inspect_for_display(reading_followups, reading_id, user.id)
        text = "Ввод отменён. Вопрос не потрачен."
        keyboard = back_to_readings()
        if current is None:
            text += " Не удалось проверить срок уточнений."
        elif session_ended(current):
            # Cancelling leaves no pending input, even if the session just ended.
            text += " " + _ended_reason(current)
            keyboard = _retry_keyboard(reading_id, label=CONTINUE_BUTTON)
            reread = await reread_button(reading_history, user.id, reading_id)
            if reread:
                keyboard = InlineKeyboardMarkup(
                    inline_keyboard=[[reread], *keyboard.inline_keyboard]
                )
        elif current.status in (ReadingFollowUpStatus.READY, ReadingFollowUpStatus.COMPLETED):
            text += f" Осталось вопросов — {current.remaining_questions}. {_terms(current)}"
            keyboard = _retry_keyboard(reading_id, label="Вернуться к уточнениям")
        elif current.status is ReadingFollowUpStatus.PROCESSING:
            text += " " + PROCESSING
        else:
            text += " Уточнения сейчас недоступны."
        await show_screen(message, Scene.MAIN_MENU, text, reply_markup=keyboard, state=state)

    async def receive_question(
        self,
        message: Message,
        state: FSMContext,
        onboarding: OnboardingService,
        reading_followups: ReadingFollowUpService,
        billing_settings: Settings,
        privacy_retention_days: int = 30,
        reading_service: ReadingService | None = None,
        reading_history: ReadingHistoryService | None = None,
    ) -> None:
        if (
            message.from_user is None
            or message.chat.type != ChatType.PRIVATE
            or message.chat.id != message.from_user.id
        ):
            return
        data = await state.get_data()
        story_id = continuation_story_id(data)
        question = _bounded_text(message)
        if question is None:
            await message.answer(INVALID)
            return
        reading_id = _stored_reading_id(data.get("reading_id"))
        user = await onboarding.current_user(message.from_user.id)
        if reading_id is None or user is None or user.privacy_status != "active":
            await state.clear()
            await message.answer(UNAVAILABLE, reply_markup=main_menu_keyboard())
            return
        hint = continuation_hint(question, message)
        if hint == WITHOUT_CONTEXT or (not hint and asks_remaining(question)):
            if hint == WITHOUT_CONTEXT:
                # Invalidate the old toggle before any read or reply can fail.
                await state.update_data(include_session_context=False, context_action=None)
            current = await reading_followups.inspect(reading_id, user.id)
            if session_ended(current):
                await offer_new_reading(
                    message,
                    state,
                    reading_id,
                    current,
                    user.id,
                    reading_service,
                    reading_history=reading_history,
                    story_id=story_id,
                )
                return
            await _answer_session_request(
                message, state, current, reading_id, data, story_id, reset=hint == WITHOUT_CONTEXT
            )
            return
        if hint:
            if hint == SMALL_TALK:
                await message.answer(f"Уточнение не потрачено. {hint}")
            else:
                await answer_continuation_hint(message, state, hint)
            return
        await state.clear()
        if not await onboarding.analysis_allowed(message.from_user.id):
            await request_consent(message, state, privacy_retention_days)
            return
        # The prompt time is only a hint to avoid a spurious “thinking” screen.
        # The service still checks ownership, expiry and allowance under lock.
        deadline = data.get("followup_until")
        if isinstance(deadline, (int, float)) and datetime.now(UTC).timestamp() >= deadline:
            checked = await inspect_for_display(reading_followups, reading_id, user.id)
            if checked is not None and session_ended(checked):
                await offer_new_reading(
                    message,
                    state,
                    reading_id,
                    checked,
                    user.id,
                    reading_service,
                    reading_history=reading_history,
                    story_id=story_id,
                    resubmit=True,
                )
                return
        await show_screen(message, Scene.FOLLOW_UP_GENERATING, WORKING, state=state)
        await show_thinking(message)
        outcome = await reading_followups.ask(
            reading_id,
            user.id,
            question,
            include_session_context=data.get("include_session_context") is True,
            expected_completed_at=_expected_time(data),
        )
        if outcome.status is ReadingFollowUpStatus.SESSION_CHANGED:
            await message.answer(CHANGED, reply_markup=_retry_keyboard(reading_id, story_id))
            return
        if outcome.status is ReadingFollowUpStatus.SUPERSEDED:
            # A newer attempt owns the screen and the answer.
            return
        if session_ended(outcome) and (outcome.idempotent or outcome.view is None):
            # The final slot may have been taken by a different request.
            # Never present that older answer as the reply to this message.
            await offer_new_reading(
                message,
                state,
                reading_id,
                outcome,
                user.id,
                reading_service,
                reading_history=reading_history,
                story_id=story_id,
                resubmit=True,
            )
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
        if outcome.status is ReadingFollowUpStatus.INVALID_QUESTION:
            expected = _expected_time(data)
            if outcome.is_love and expected is not None:
                current = await reading_followups.inspect(reading_id, user.id)
                if (
                    current.status is not ReadingFollowUpStatus.COMPLETED
                    or not current.is_love
                    or current.view is None
                    or current.view.completed_at != expected
                    or current.view.reading_id != reading_id
                    or current.remaining_questions <= 0
                    or current.view.safety_high_risk
                ):
                    await message.answer(
                        CHANGED, reply_markup=_retry_keyboard(reading_id, story_id)
                    )
                    return
                # A rejected request did not use this turn. Keep the selected dialogue
                # and issue a fresh toggle rather than silently changing its scope.
                await show_followup_question(
                    message,
                    state,
                    reading_id,
                    current,
                    story_id=story_id,
                    include=data.get("include_session_context") is True,
                    retry_hint=BOUNDARY_HINT,
                )
                return
            restored: dict[str, object] = {"reading_id": str(reading_id)}
            retry_hint = INVALID
            if data.get("love_followup") is True or outcome.is_love:
                restored["love_followup"] = True
                retry_hint = BOUNDARY_HINT if outcome.is_love else INVALID
            if story_id is not None:
                restored[STORY_CONTINUATION_ID_KEY] = str(story_id)
            await show_screen(
                message,
                Scene.FOLLOW_UP_QUESTION,
                retry_hint,
                reply_markup=_cancel_keyboard(story_id, restored),
                state=state,
            )
            await state.set_data(restored)
            await state.set_state(ReadingFollowUpStates.waiting_for_question)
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


def _terms(current: ReadingFollowUpResultView) -> str:
    if current.session_expires_at is not None:
        return f"Без доплаты {session_deadline(current.session_expires_at)}."
    return "Сеанс длится 24 часа с открытия полного разбора. Доплачивать не нужно."


def _ended_reason(current: ReadingFollowUpResultView) -> str:
    return SESSION_EXPIRED if current.status is ReadingFollowUpStatus.EXPIRED else SESSION_EXHAUSTED


async def offer_new_reading(
    message: Message,
    state: FSMContext,
    reading_id: UUID,
    current: ReadingFollowUpResultView,
    user_id: UUID,
    reading_service: ReadingService | None,
    *,
    reading_history: ReadingHistoryService | None = None,
    story_id: UUID | None = None,
    resubmit: bool = False,
) -> None:
    await state.clear()
    try:
        can_include = reading_service is not None and await reading_service.can_continue_from(
            reading_id, user_id
        )
    except Exception:
        # A missing optional source must not block the already paid answer.
        logger.warning("reading_update_source_check_failed")
        can_include = False
    text = _ended_reason(current)
    if resubmit:
        text += (
            " Новый разбор не начат. Если хотите продолжить, после выбора отправьте текст ещё раз."
        )
    text += (
        "\n\nДля полной версии нового разбора нужен 1 сеанс. "
        "Он спишется только после подтверждения.\n\n"
    )
    if can_include:
        text += "Учесть прошлый вопрос? Ответ и уточнения не перенесу."
    else:
        text += "Текст прошлого вопроса недоступен. Можно начать заново."
    text += f" {UPDATE_TIME_NOTE}"
    data, keyboard = prepare_choice(
        reading_id,
        story_id,
        can_include=can_include,
        reread=await reread_button(reading_history, user_id, reading_id),
    )
    await show_screen(
        message,
        Scene.FOLLOW_UP_ALREADY_USED,
        text,
        reply_markup=_with_replay(current, keyboard, story_id),
        state=state,
    )
    await state.set_data(data)
    await state.set_state(ReadingUpdateStates.choosing)


async def _answer_session_request(
    message: Message,
    state: FSMContext,
    current: ReadingFollowUpResultView,
    reading_id: UUID,
    data: dict[str, object],
    story_id: UUID | None,
    *,
    reset: bool,
) -> None:
    """Read the owned session or renew the prompt after a text opt-out."""
    if current.status is ReadingFollowUpStatus.NOT_ELIGIBLE:
        text = UNAVAILABLE
    elif current.status is ReadingFollowUpStatus.PROCESSING:
        text = PROCESSING
    elif current.status not in (ReadingFollowUpStatus.READY, ReadingFollowUpStatus.COMPLETED):
        text = CHANGED
    elif current.remaining_questions <= 0:
        text = SESSION_EXHAUSTED
    elif (current.view is not None and current.view.reading_id != reading_id) or (
        current.view.completed_at if current.view else None
    ) != _expected_time(data):
        text = CHANGED
    elif reset:
        await show_followup_question(
            message, state, reading_id, current, story_id=story_id, retry_hint=WITHOUT_CONTEXT
        )
        return
    else:
        await message.answer(
            f"Осталось вопросов — {current.remaining_questions}. {_terms(current)} "
            "Уточнение не потрачено."
        )
        return
    await state.clear()
    await message.answer(text, reply_markup=_return_keyboard(story_id))


async def show_followup_question(
    message: Message,
    state: FSMContext,
    reading_id: UUID,
    current: ReadingFollowUpResultView,
    *,
    story_id: UUID | None = None,
    story_context: str = "",
    include: bool = False,
    retry_hint: str | None = None,
) -> None:
    """Scope the choice to one question and to the answer the user saw."""
    view = current.view
    data: dict[str, object] = {"reading_id": str(reading_id)}
    if story_id is not None:
        data[STORY_CONTINUATION_ID_KEY] = str(story_id)
    keyboard = _cancel_keyboard(story_id, data)
    data["love_followup"] = current.is_love
    terms = _terms(current)
    if current.session_expires_at is not None:
        data["followup_until"] = current.session_expires_at.timestamp()
    text = (LOVE_PROMPT if current.is_love else PROMPT).format(
        remaining=current.remaining_questions, terms=terms
    )
    if story_context:
        text = f"{story_context}\n\n{text}"
    if retry_hint:
        text = f"{retry_hint}\n\n{text}"
    if current.status is ReadingFollowUpStatus.COMPLETED and view is not None:
        data["expected_completed_at"] = view.completed_at.isoformat()
        if not view.safety_high_risk:
            # A previous prompt for this same answer must not change the new choice.
            token = CONTEXT_PREFIX + uuid4().hex
            data["context_action"] = token
            data["include_session_context"] = include
            label = "Только по разбору" if include else "Учесть диалог"
            text += "\n\n" + (WITH_DIALOGUE if include else WITHOUT_DIALOGUE)
            keyboard = InlineKeyboardMarkup(
                inline_keyboard=[
                    [InlineKeyboardButton(text=label, callback_data=token)],
                    *keyboard.inline_keyboard,
                ]
            )
        keyboard = _with_replay(current, keyboard, story_id)
    # Fail closed even when replacing an earlier one-use context choice.
    await state.clear()
    await show_screen(
        message,
        Scene.FOLLOW_UP_QUESTION,
        text,
        reply_markup=keyboard,
        state=state,
    )
    await state.set_data(data)
    await state.set_state(ReadingFollowUpStates.waiting_for_question)


def _expected_time(data: dict[str, object]) -> datetime | None:
    value = data.get("expected_completed_at")
    if not isinstance(value, str):
        return None
    try:
        return datetime.fromisoformat(value)
    except ValueError:
        return None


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
        sections.append(
            f"Осталось уточняющих вопросов — {outcome.remaining_questions}. {_terms(outcome)}"
        )
    else:
        used = "Все 3 уточнения использованы."
        if outcome.session_expires_at is not None:
            used += (
                f" Последний ответ можно открыть {session_deadline(outcome.session_expires_at)}."
            )
        sections.append(used + " Полная версия нового разбора — 1 сеанс после подтверждения.")
    if subscriptions_enabled:
        sections.append(SUBSCRIPTION_PROMO_TEXT)
    chunks = chunk_sections(tuple(sections))
    keyboard = _followup_result_keyboard(
        view.reading_id,
        outcome.remaining_questions,
        subscriptions_enabled=subscriptions_enabled,
        story_id=story_id,
    )
    try:
        for index, chunk in enumerate(chunks):
            markup = keyboard if index == len(chunks) - 1 else None
            if index == 0:
                await send_artifact(
                    message, Scene.FOLLOW_UP_RESULT, chunk, reply_markup=markup, state=state
                )
            else:
                await message.answer(chunk, reply_markup=markup)
        if chunks:
            await mark_reading_displayed(state, view.reading_id)
    except TelegramAPIError:
        logger.warning("reading_followup_delivery_failed")
        await show_screen(
            message,
            Scene.FOLLOW_UP_FAILED,
            DELIVERY_FAILED
            + (
                f" Повтор доступен {session_deadline(outcome.session_expires_at)}."
                if outcome.session_expires_at is not None
                else ""
            ),
            reply_markup=_with_replay(outcome, _return_keyboard(story_id), story_id),
            state=state,
        )


def _replay_callback(view: ReadingFollowUpView, story_id: UUID | None) -> str:
    # 16-byte reading ID, optional 16-byte navigation target and 8-byte version.
    # With the prefix this takes at most 63 of Telegram's 64 callback bytes.
    version = round(view.completed_at.timestamp() * 1_000_000)
    payload = view.reading_id.bytes + (story_id.bytes if story_id else b"") + version.to_bytes(8)
    return REPLAY_PREFIX + urlsafe_b64encode(payload).decode("ascii").rstrip("=")


def _replay_target(data: str | None) -> tuple[UUID, UUID | None] | None:
    if not data or not data.startswith(REPLAY_PREFIX):
        return None
    try:
        payload = urlsafe_b64decode(data.removeprefix(REPLAY_PREFIX) + "==")
    except (Base64Error, ValueError):
        return None
    if len(payload) not in (24, 40):
        return None
    story_id = UUID(bytes=payload[16:32]) if len(payload) == 40 else None
    return UUID(bytes=payload[:16]), story_id


def _with_replay(
    outcome: ReadingFollowUpResultView, keyboard: InlineKeyboardMarkup, story_id: UUID | None = None
) -> InlineKeyboardMarkup:
    if outcome.status is not ReadingFollowUpStatus.COMPLETED or outcome.view is None:
        return keyboard
    button = InlineKeyboardButton(
        text="Показать последний ответ", callback_data=_replay_callback(outcome.view, story_id)
    )
    return InlineKeyboardMarkup(inline_keyboard=[[button], *keyboard.inline_keyboard])


def _handoff_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text=MENU_BUTTON, callback_data="report:menu")]]
    )


def _cancel_keyboard(story_id: UUID | None, data: dict[str, object]) -> InlineKeyboardMarkup:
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
    token = f"{CANCEL_PREFIX}:{uuid4().hex}"
    data["cancel_action"] = token
    return InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text="Отмена", callback_data=token)]]
    )


def _followup_result_keyboard(
    reading_id: UUID,
    remaining: int,
    *,
    subscriptions_enabled: bool,
    story_id: UUID | None = None,
) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    callback = (
        story_question_callback(story_id, reading_id)
        if story_id is not None
        else f"{FOLLOWUP_NAMESPACE}:ask:{reading_id}"
    )
    label = f"Ещё вопрос · осталось {remaining}" if remaining > 0 else REPLAY_OR_NEW
    rows.append([InlineKeyboardButton(text=label, callback_data=callback)])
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


def _retry_keyboard(
    reading_id: UUID, story_id: UUID | None = None, *, label: str = RETRY_BUTTON
) -> InlineKeyboardMarkup:
    callback = (
        story_question_callback(story_id, reading_id)
        if story_id is not None
        else f"{FOLLOWUP_NAMESPACE}:ask:{reading_id}"
    )
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text=label, callback_data=callback)],
            *back_to_readings(story_id).inline_keyboard,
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
