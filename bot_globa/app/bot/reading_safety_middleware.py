"""Stop unsafe reading intake before any persona handler runs.

Check private questions before they can be saved in the FSM or passed to a persona.
The transport inbox is separate. Its encrypted update is erased on terminal processing.
"""

import logging
from collections.abc import Awaitable, Callable, Iterable
from contextlib import suppress
from typing import Any, Protocol

from aiogram import BaseMiddleware
from aiogram.enums import ChatType
from aiogram.exceptions import TelegramAPIError
from aiogram.types import CallbackQuery, Message, TelegramObject

from app.bot.horoscope_flow import horoscope_safety_intake
from app.bot.horoscope_question import SCOPE_CHOICE_KEY, period_reply
from app.bot.persona_flows import MVP_READING_FLOWS
from app.bot.personal_oracle_handlers import (
    PENDING_QUESTION_KEY,
    PERSONAL_QUESTION_RESUME_PREFIXES,
    personal_oracle_safety_intake,
)
from app.bot.privacy_confirmation import DeletionStates
from app.bot.reading_followup_handlers import followup_safety_intake
from app.bot.reading_story_link_handlers import ReadingStoryLinkStates
from app.bot.safety_intake import SafetyIntake
from app.bot.states import (
    HoroscopeStates,
    IntakeStates,
    MemoryStates,
    OnboardingStates,
    ReadingStoryStates,
    ReadingUpdateStates,
)
from app.domain.oracle_safety import OracleInputSafetyClassifier
from app.services.oracle_crisis_handoff import OracleCrisisHandoffService

logger = logging.getLogger(__name__)

# These private screens may receive a personal disclosure instead of the expected value.
# In particular, a crisis message must never be sent to the geocoding provider.
_PRIVATE_TEXT_STATES = frozenset(
    {
        None,
        DeletionStates.confirming.state,
        OnboardingStates.waiting_for_consent.state,
        HoroscopeStates.waiting_for_birth_place.state,
        HoroscopeStates.waiting_for_birth_date.state,
        HoroscopeStates.waiting_for_birth_time.state,
        MemoryStates.waiting_for_correction.state,
        ReadingStoryStates.waiting_for_title.state,
        ReadingUpdateStates.choosing.state,
        ReadingUpdateStates.waiting_for_change.state,
        ReadingStoryLinkStates.waiting_for_title.state,
    }
)


class _StateContext(Protocol):
    async def get_state(self) -> str | None: ...

    async def get_data(self) -> dict[str, Any]: ...

    async def clear(self) -> None: ...


def mvp_safety_intakes() -> tuple[SafetyIntake, ...]:
    """Every intake surface that may carry a user-authored question."""
    return (
        *(flow.safety_intake() for flow in MVP_READING_FLOWS),
        personal_oracle_safety_intake(),
        horoscope_safety_intake(),
        followup_safety_intake(),
    )


class ReadingSafetyHandoffMiddleware(BaseMiddleware):
    """Intercept unsafe question/context input for every reading intake."""

    def __init__(
        self,
        intakes: Iterable[SafetyIntake] | None = None,
        classifier: OracleInputSafetyClassifier | None = None,
        handoffs: OracleCrisisHandoffService | None = None,
    ) -> None:
        resolved = tuple(intakes) if intakes is not None else mvp_safety_intakes()
        self._classifier = classifier or OracleInputSafetyClassifier()
        self._handoffs = handoffs or OracleCrisisHandoffService()
        self._by_question_state = {intake.question_state: intake for intake in resolved}
        self._by_context_state = {
            intake.context_state: intake for intake in resolved if intake.context_state is not None
        }
        self._skip_context_callbacks = {
            intake.skip_context_callback
            for intake in resolved
            if intake.skip_context_callback is not None
        }

    async def __call__(
        self,
        handler: Callable[[TelegramObject, dict[str, Any]], Awaitable[Any]],
        event: TelegramObject,
        data: dict[str, Any],
    ) -> Any:
        state = data.get("state")
        if state is None:
            return await handler(event, data)

        state_context: _StateContext = state
        request = await self._reading_input(event, state_context)
        if request is None:
            return await handler(event, data)

        intake, question, context = request
        safety = self._classifier.classify(question, context)
        if safety.may_reach_persona_prompt:
            return await handler(event, data)

        await state_context.clear()
        handoff = self._handoffs.build(
            safety.action,
            safety.categories,
            locale=_locale(event),
        )
        logger.info(
            "oracle_crisis_handoff persona=%s action=%s categories=%s locale=%s",
            intake.persona_code,
            safety.action.value,
            ",".join(category.value for category in safety.categories),
            handoff.locale,
        )
        text = self._handoffs.render_text(handoff)
        markup = intake.handoff_keyboard()
        # Plain text on purpose: this screen carries the help contacts, so it must not depend
        # on Telegram accepting a photo, and an illustration would decorate a hand-off whose
        # whole job is to leave the mystical flow.
        if isinstance(event, CallbackQuery):
            # An old callback may already have expired. Its acknowledgement must
            # never be a prerequisite for sending help to this private chat.
            with suppress(TelegramAPIError):
                await event.answer()
            if isinstance(event.message, Message):
                await event.message.answer(text, reply_markup=markup)
        elif isinstance(event, Message):
            await event.answer(text, reply_markup=markup)
        return None

    async def _reading_input(
        self, event: TelegramObject, state: _StateContext
    ) -> tuple[SafetyIntake, str, str | None] | None:
        if isinstance(event, CallbackQuery):
            if (
                not isinstance(event.message, Message)
                or event.message.chat.type != ChatType.PRIVATE
            ):
                return None
            if (event.data or "").startswith(PERSONAL_QUESTION_RESUME_PREFIXES):
                # An older release may have saved this draft without checking it.
                # Both resume handlers read by key regardless of the current state.
                pending = (await state.get_data()).get(PENDING_QUESTION_KEY)
                if isinstance(pending, str):
                    return personal_oracle_safety_intake(), pending, None
                return None
            if event.data not in self._skip_context_callbacks:
                return None
        elif (
            not isinstance(event, Message) or event.chat.type != ChatType.PRIVATE or not event.text
        ):
            return None

        state_name = await state.get_state()
        if isinstance(event, Message) and event.text:
            # Responding by text resumes the same saved question as a scope button.
            if state_name == IntakeStates.waiting_for_conversation.state and period_reply(
                event.text
            ):
                data = await state.get_data()
                pending = data.get(PENDING_QUESTION_KEY)
                if data.get(SCOPE_CHOICE_KEY) and isinstance(pending, str):
                    return personal_oracle_safety_intake(), pending, None
            if state_name in _PRIVATE_TEXT_STATES:
                return personal_oracle_safety_intake(), event.text, None
            if state_name in self._by_question_state:
                return self._by_question_state[state_name], event.text, None

        if state_name is None or state_name not in self._by_context_state:
            return None
        question = (await state.get_data()).get("question")
        if not isinstance(question, str):
            if isinstance(event, Message) and event.text:
                return self._by_context_state[state_name], event.text, None
            return None
        context = event.text if isinstance(event, Message) else None
        return self._by_context_state[state_name], question, context


def _locale(event: TelegramObject) -> str | None:
    if isinstance(event, CallbackQuery):
        return event.from_user.language_code
    if isinstance(event, Message) and event.from_user is not None:
        return event.from_user.language_code
    return None
