"""Persona-neutral Telegram FSM for structured oracle readings.

`create_persona_router` builds one isolated router per persona from a `PersonaFlow`;
a persona may apply an additional local guard before a question enters the reading.
"""

import asyncio
import logging
from collections.abc import Awaitable, Mapping
from uuid import UUID

from aiogram import F, Router
from aiogram.exceptions import TelegramAPIError
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, InlineKeyboardMarkup, Message

from app.bot import texts
from app.bot.consent import DESTINATION, ensure_consent, request_consent
from app.bot.home_question import accepts_question, show_home
from app.bot.keyboards import products_keyboard
from app.bot.love_intake import answer_love_hint, love_input_hint
from app.bot.memory_keyboards import memory_disabled_keyboard
from app.bot.numa_runtime_analytics import typed_question
from app.bot.persona_flow import (
    CONTEXT_LIMIT,
    INVALID_TEXT,
    NOT_ONBOARDED,
    QUESTION_EXAMPLE,
    QUESTION_LIMIT,
    QUESTION_PROMPT,
    UNLOCKING,
    PersonaFlow,
    PersonaReadingBundle,
)
from app.bot.persona_flows import REFLECTION_HINT
from app.bot.reading_offer import history_title
from app.bot.reading_refund_retry import offer_retry
from app.bot.reading_renderer import (
    render_full,
    render_micro_preview,
    render_preview,
    render_reveal,
)
from app.bot.reading_return import mark_reading_displayed
from app.bot.reading_story_context import continuation_story_id, target_story_keyboard
from app.bot.reading_unlock_guard import mark_full_delivered
from app.bot.reading_update import UPDATE_SOURCE, prompt_for_change, update_source
from app.bot.scene_media import Scene, answer_scene
from app.bot.screen import forget_screen, show_screen, show_thinking
from app.bot.states import DIRECT_MODE_KEY, IntakeStates
from app.bot.tarot_art import card_art
from app.config import Settings
from app.domain.billing import BillingCatalog
from app.domain.conversion_experiment import FreePreviewVariant
from app.domain.reading_checkout_resume import ReadingCheckoutTarget
from app.providers.analytics import OracleProductEvent
from app.providers.numa_product_analytics import QuestionOrigin
from app.services.monetized_reading import MonetizedReadingStatus
from app.services.numa_reading_funnel_signal import (
    record_free_answer_delivered,
    record_full_answer_delivered,
)
from app.services.onboarding import OnboardingService, TelegramIdentity
from app.services.oracle_product_analytics import OracleProductAnalytics
from app.services.persona_reading import PersonaPreviewOutcome, PersonaPreviewRequest
from app.services.preview_entitlement import ReadingPreviewVisibility
from app.services.reading_generation import ReadingGenerationStatus
from app.services.reading_history import ReadingHistoryService

logger = logging.getLogger(__name__)

TOPIC_UNAVAILABLE = "Эта тема недоступна."

PersonaReadings = Mapping[str, PersonaReadingBundle]


def create_persona_router(flow: PersonaFlow) -> Router:
    """Register the complete reading flow for one persona under its own namespace."""
    handlers = PersonaReadingHandlers(flow)
    router = Router(name=flow.namespace)

    router.message.register(handlers.start_from_command, Command(flow.namespace))
    # A shared or advertised link promises one scenario; landing on the menu instead
    # makes the reader navigate to what they already chose.
    router.message.register(
        handlers.start_from_command,
        CommandStart(deep_link=True, magic=F.args == flow.namespace),
    )
    router.message.register(handlers.receive_question, flow.states.waiting_for_question)
    router.message.register(handlers.receive_context, flow.states.waiting_for_context)
    router.message.register(handlers.already_generating, flow.states.generating)

    callbacks = router.callback_query
    callbacks.register(handlers.start_from_menu, F.data == f"menu:{flow.namespace}")
    callbacks.register(
        handlers.accept_onboarding_consent,
        F.data == f"onboarding:consent:{flow.namespace}",
    )
    callbacks.register(
        handlers.restart,
        F.data.in_({flow.callback("new"), flow.callback("cancel")}),
    )
    callbacks.register(handlers.to_main_menu, F.data == flow.callback("menu"))
    callbacks.register(handlers.show_history, F.data == flow.callback("history"))
    callbacks.register(
        handlers.show_history_page,
        F.data.startswith(flow.callback("history", "page", "")),
    )
    callbacks.register(
        handlers.open_from_history,
        F.data.startswith(flow.callback("history", "open", "")),
    )
    callbacks.register(handlers.select_topic, F.data.startswith(flow.callback("topic", "")))
    callbacks.register(
        handlers.show_example,
        flow.states.waiting_for_question,
        F.data == flow.callback("example"),
    )
    callbacks.register(
        handlers.skip_context,
        flow.states.waiting_for_context,
        F.data == flow.callback("context", "skip"),
    )
    callbacks.register(handlers.retry, F.data.startswith(flow.callback("retry", "")))
    callbacks.register(handlers.unlock, F.data.startswith(flow.callback("unlock", "")))
    return router


class PersonaReadingHandlers:
    """Every handler for one persona; the flow supplies namespace, states and copy."""

    def __init__(self, flow: PersonaFlow) -> None:
        self._flow = flow

    # ------------------------------------------------------------------ entry ---

    async def start_from_command(
        self,
        message: Message,
        state: FSMContext,
        onboarding: OnboardingService,
        privacy_retention_days: int,
    ) -> None:
        if message.from_user is None:
            return
        if await self._ready_for_persona(
            message,
            message.from_user.id,
            state,
            onboarding,
            privacy_retention_days,
            TelegramIdentity(
                telegram_user_id=message.from_user.id,
                username=message.from_user.username,
                first_name=message.from_user.first_name,
                language=message.from_user.language_code,
            ),
        ):
            await self.show_topics(message, state)

    async def start_from_menu(
        self,
        callback: CallbackQuery,
        state: FSMContext,
        onboarding: OnboardingService,
        privacy_retention_days: int,
    ) -> None:
        await callback.answer()
        if not isinstance(callback.message, Message):
            return
        if await self._ready_for_persona(
            callback.message,
            callback.from_user.id,
            state,
            onboarding,
            privacy_retention_days,
            TelegramIdentity(
                telegram_user_id=callback.from_user.id,
                username=callback.from_user.username,
                first_name=callback.from_user.first_name,
                language=callback.from_user.language_code,
            ),
        ):
            await self.show_topics(callback.message, state)

    async def accept_onboarding_consent(
        self,
        callback: CallbackQuery,
        state: FSMContext,
        onboarding: OnboardingService,
    ) -> None:
        await callback.answer()
        if not isinstance(callback.message, Message):
            return
        if await onboarding.current_user(callback.from_user.id) is None:
            await onboarding.start(
                TelegramIdentity(
                    telegram_user_id=callback.from_user.id,
                    username=callback.from_user.username,
                    first_name=callback.from_user.first_name,
                    language=callback.from_user.language_code,
                )
            )
        await onboarding.accept_consent(callback.from_user.id)
        data = await state.get_data()
        if UPDATE_SOURCE in data and data.get(DESTINATION) == self._flow.namespace:
            await prompt_for_change(callback.message, state)
            return
        await self.show_topics(callback.message, state)

    async def restart(
        self,
        callback: CallbackQuery,
        state: FSMContext,
        onboarding: OnboardingService,
        privacy_retention_days: int,
    ) -> None:
        await self.start_from_menu(callback, state, onboarding, privacy_retention_days)

    async def to_main_menu(self, callback: CallbackQuery, state: FSMContext) -> None:
        await callback.answer()
        await state.clear()
        if isinstance(callback.message, Message):
            await show_home(callback.message, state)

    # ------------------------------------------------------------------ intake ---

    async def select_topic(
        self,
        callback: CallbackQuery,
        state: FSMContext,
        onboarding: OnboardingService,
        privacy_retention_days: int,
        oracle_analytics: OracleProductAnalytics | None = None,
    ) -> None:
        await callback.answer()
        if not isinstance(callback.message, Message):
            return
        if not await ensure_consent(
            callback.message,
            callback.from_user.id,
            state,
            onboarding,
            privacy_retention_days,
            destination=self._flow.namespace,
        ):
            return
        topic = (callback.data or "").removeprefix(self._flow.callback("topic", ""))
        if topic not in self._flow.topic_labels:
            await show_screen(
                callback.message,
                self._entry_scene,
                TOPIC_UNAVAILABLE,
                state=state,
                reply_markup=self._flow.topics_keyboard(),
            )
            return
        user = await onboarding.current_user(callback.from_user.id)
        if user is not None and oracle_analytics is not None:
            await oracle_analytics.track(
                user.id,
                OracleProductEvent.PERSONA_SELECTED,
                {
                    "persona_code": self._flow.persona_code,
                    "topic_code": topic,
                },
            )
        await state.set_data({"topic": topic})
        await state.set_state(self._flow.states.waiting_for_question)
        await show_screen(
            callback.message,
            Scene.QUESTION,
            QUESTION_PROMPT,
            state=state,
            reply_markup=self._flow.question_keyboard(),
        )

    async def show_example(self, callback: CallbackQuery, state: FSMContext) -> None:
        await callback.answer()
        if not isinstance(callback.message, Message):
            return
        data = await state.get_data()
        topic = data.get("topic")
        example = self._flow.topic_examples.get(str(topic))
        if example is None:
            await show_screen(
                callback.message,
                Scene.QUESTION_ERROR,
                TOPIC_UNAVAILABLE,
                state=state,
                reply_markup=self._flow.topics_keyboard(),
            )
            return
        await show_screen(
            callback.message,
            Scene.QUESTION,
            QUESTION_EXAMPLE.format(example=example),
            state=state,
            reply_markup=self._flow.question_keyboard(),
        )

    async def receive_question(
        self,
        message: Message,
        state: FSMContext,
        onboarding: OnboardingService,
        persona_readings: PersonaReadings,
        privacy_retention_days: int,
        *,
        continuation_reading_id: UUID | None = None,
    ) -> None:
        if message.from_user is None:
            return
        if not await ensure_consent(
            message,
            message.from_user.id,
            state,
            onboarding,
            privacy_retention_days,
            destination=self._flow.namespace,
        ):
            return
        text = _bounded_text(message, maximum=QUESTION_LIMIT)
        if text is None:
            await show_screen(
                message,
                Scene.QUESTION_ERROR,
                INVALID_TEXT,
                state=state,
                reply_markup=self._flow.question_keyboard(),
            )
            return
        if self._flow.namespace in ("love", "psy") and (hint := love_input_hint(text, message)):
            await answer_love_hint(message, state, hint)
            return
        if self._flow.namespace == "psy" and not accepts_question(message, home=False):
            await message.answer(REFLECTION_HINT)
            return
        data = await state.update_data(question=text)
        # The same general Tarot callback also lives in Daily's secondary menu.
        ambiguous = (
            self._flow.namespace == "tarot"
            and data.get("topic") == "general_forecast"
            and update_source(data) is None
            and continuation_story_id(data) is None
        )
        with typed_question(
            message, QuestionOrigin.UNKNOWN if ambiguous else QuestionOrigin.DIRECT
        ):
            await self._generate_new(
                message,
                message.from_user.id,
                state,
                onboarding,
                persona_readings,
                context=None,
                continuation_reading_id=continuation_reading_id,
            )

    async def receive_context(
        self,
        message: Message,
        state: FSMContext,
        onboarding: OnboardingService,
        persona_readings: PersonaReadings,
        privacy_retention_days: int,
    ) -> None:
        if message.from_user is None:
            return
        if not await ensure_consent(
            message,
            message.from_user.id,
            state,
            onboarding,
            privacy_retention_days,
            destination=self._flow.namespace,
        ):
            return
        context = _bounded_text(message, maximum=CONTEXT_LIMIT)
        if context is None:
            await show_screen(
                message,
                Scene.QUESTION_ERROR,
                INVALID_TEXT,
                state=state,
                reply_markup=self._flow.context_keyboard(),
            )
            return
        await self._generate_new(
            message,
            message.from_user.id,
            state,
            onboarding,
            persona_readings,
            context=context,
        )

    async def skip_context(
        self,
        callback: CallbackQuery,
        state: FSMContext,
        onboarding: OnboardingService,
        persona_readings: PersonaReadings,
        privacy_retention_days: int,
    ) -> None:
        await callback.answer()
        if not isinstance(callback.message, Message):
            return
        if not await ensure_consent(
            callback.message,
            callback.from_user.id,
            state,
            onboarding,
            privacy_retention_days,
            destination=self._flow.namespace,
        ):
            return
        await self._generate_new(
            callback.message,
            callback.from_user.id,
            state,
            onboarding,
            persona_readings,
            context=None,
        )

    async def already_generating(self, message: Message, state: FSMContext) -> None:
        await show_screen(
            message,
            Scene.GENERATION_IN_PROGRESS,
            self._flow.texts.already_processing,
            state=state,
        )

    # ----------------------------------------------------------------- history ---

    async def show_history(
        self,
        callback: CallbackQuery,
        state: FSMContext,
        onboarding: OnboardingService,
        reading_history: ReadingHistoryService,
    ) -> None:
        await callback.answer()
        if isinstance(callback.message, Message):
            await self._show_history(
                callback.message,
                callback.from_user.id,
                state,
                onboarding,
                reading_history,
                page=0,
            )

    async def show_history_page(
        self,
        callback: CallbackQuery,
        state: FSMContext,
        onboarding: OnboardingService,
        reading_history: ReadingHistoryService,
    ) -> None:
        await callback.answer()
        if not isinstance(callback.message, Message):
            return
        prefix = self._flow.callback("history", "page", "")
        try:
            page = int((callback.data or "").removeprefix(prefix))
        except ValueError:
            page = 0
        await self._show_history(
            callback.message,
            callback.from_user.id,
            state,
            onboarding,
            reading_history,
            page=max(page, 0),
        )

    async def open_from_history(
        self,
        callback: CallbackQuery,
        state: FSMContext,
        onboarding: OnboardingService,
        persona_readings: PersonaReadings,
    ) -> None:
        await callback.answer()
        await self._regenerate(
            callback,
            state,
            onboarding,
            persona_readings,
            prefix=self._flow.callback("history", "open", ""),
            notice=self._flow.texts.opening,
            notice_scene=Scene.HISTORY_OPEN,
        )

    # ------------------------------------------------------------------ result ---

    async def retry(
        self,
        callback: CallbackQuery,
        state: FSMContext,
        onboarding: OnboardingService,
        persona_readings: PersonaReadings,
    ) -> None:
        await callback.answer()
        await self._regenerate(
            callback,
            state,
            onboarding,
            persona_readings,
            prefix=self._flow.callback("retry", ""),
            notice=self._flow.texts.processing,
            notice_scene=Scene.GENERATING,
        )

    async def unlock(
        self,
        callback: CallbackQuery,
        state: FSMContext,
        onboarding: OnboardingService,
        persona_readings: PersonaReadings,
        billing_catalog: BillingCatalog,
        billing_settings: Settings,
    ) -> None:
        await callback.answer()
        if not isinstance(callback.message, Message):
            return
        user = await onboarding.current_user(callback.from_user.id)
        if user is None:
            await state.clear()
            await callback.message.answer(NOT_ONBOARDED)
            return
        reading_id = _reading_id(callback.data, self._flow.callback("unlock", ""))
        if reading_id is None:
            await self._answer_unavailable(callback.message, state)
            return
        bundle = persona_readings[self._flow.persona_code]
        await show_screen(callback.message, Scene.UNLOCKING, UNLOCKING, state=state)
        await show_thinking(callback.message)
        unlocked = await bundle.monetized.unlock_full(reading_id, user.id)
        if await offer_retry(
            callback.message,
            state,
            unlocked,
            ReadingCheckoutTarget(reading_id, self._flow.persona_code),
            bundle.monetized,
        ):
            return
        if unlocked.status is MonetizedReadingStatus.INSUFFICIENT_CREDITS:
            await show_screen(
                callback.message,
                Scene.INSUFFICIENT_CREDITS,
                texts.PAYWALL.format(price=bundle.full_price_label),
                state=state,
                reply_markup=products_keyboard(
                    billing_catalog,
                    billing_settings,
                    resume_callback=self._flow.callback("unlock", str(reading_id)),
                ),
            )
            return
        if unlocked.status is MonetizedReadingStatus.FULL_COMPLETED:
            outcome = await self._generated(
                bundle.use_case.generate_existing_preview(reading_id, user.id)
            )
            if outcome is not None and _is_complete(outcome):
                await self._send_full(callback.message, state, outcome, bundle, user.id)
                return
        await show_screen(
            callback.message,
            Scene.GENERATION_FAILED,
            self._flow.texts.unlock_failed,
            state=state,
            reply_markup=self._flow.result_keyboard(),
        )

    # ----------------------------------------------------------------- internal ---

    async def _ready_for_persona(
        self,
        message: Message,
        telegram_user_id: int,
        state: FSMContext,
        onboarding: OnboardingService,
        privacy_retention_days: int,
        identity: TelegramIdentity,
    ) -> bool:
        return await ensure_consent(
            message,
            telegram_user_id,
            state,
            onboarding,
            privacy_retention_days,
            identity=identity,
            destination=self._flow.namespace,
        )

    async def _request_consent(
        self,
        message: Message,
        state: FSMContext,
        privacy_retention_days: int,
    ) -> None:
        await request_consent(
            message,
            state,
            privacy_retention_days,
            destination=self._flow.namespace,
        )

    async def show_topics(self, message: Message, state: FSMContext) -> None:
        await state.clear()
        if self._flow.namespace == "psy":
            # Topic buttons are shortcuts. A message here already has an explicit practice.
            await state.update_data({DIRECT_MODE_KEY: self._flow.namespace})
            await state.set_state(IntakeStates.waiting_for_conversation)
        await show_screen(
            message,
            self._entry_scene,
            self._flow.texts.welcome,
            state=state,
            reply_markup=self._flow.topics_keyboard(),
        )

    async def _show_history(
        self,
        message: Message,
        telegram_user_id: int,
        state: FSMContext,
        onboarding: OnboardingService,
        history: ReadingHistoryService,
        *,
        page: int,
    ) -> None:
        await state.clear()
        user = await onboarding.current_user(telegram_user_id)
        if user is None:
            await message.answer(NOT_ONBOARDED)
            return
        history_page = await history.list_ready(user.id, self._flow.persona_code, page=page)
        labels = [
            (
                item.reading_id,
                history_title(
                    f"{self._flow.topic_labels.get(item.topic, self._flow.texts.history_fallback)}"
                    f" · {item.created_at:%d.%m.%Y}",
                    item.status,
                ),
            )
            for item in history_page.items
        ]
        await show_screen(
            message,
            Scene.HISTORY if labels else Scene.HISTORY_EMPTY,
            self._flow.texts.history_title if labels else self._flow.texts.history_empty,
            state=state,
            reply_markup=self._flow.history_keyboard(
                labels,
                page=history_page.page,
                has_next=history_page.has_next,
            ),
        )

    async def _generate_new(
        self,
        message: Message,
        telegram_user_id: int,
        state: FSMContext,
        onboarding: OnboardingService,
        persona_readings: PersonaReadings,
        *,
        context: str | None,
        continuation_reading_id: UUID | None = None,
    ) -> None:
        user = await onboarding.current_user(telegram_user_id)
        data = await state.get_data()
        topic = data.get("topic")
        question = data.get("question")
        story_id = continuation_story_id(data)
        if user is None or not isinstance(topic, str) or not isinstance(question, str):
            await state.clear()
            await self._answer_unavailable(message, state)
            return
        # Legacy context prompts may still contain a previously saved question.
        if self._flow.namespace in ("love", "psy") and (
            hint := love_input_hint(question, message if context else None, context=context)
        ):
            data.pop("question", None)
            await state.set_data(data)
            await state.set_state(self._flow.states.waiting_for_question)
            await answer_love_hint(message, state, hint)
            return
        bundle = persona_readings[self._flow.persona_code]
        await state.set_state(self._flow.states.generating)
        await show_screen(message, Scene.GENERATING, self._flow.texts.processing, state=state)
        await show_thinking(message)
        try:
            reading_id = await bundle.use_case.create_draft(
                user.id,
                PersonaPreviewRequest(
                    topic=topic,
                    question=question,
                    context=context,
                    continuation_reading_id=continuation_reading_id,
                ),
            )
        except (LookupError, ValueError):
            await state.clear()
            await self._answer_unavailable(message, state)
            return
        # The spread is already drawn, so revealing it runs alongside the interpretation
        # rather than before it: the wait becomes the reveal instead of growing by it.
        generation = asyncio.ensure_future(
            self._generated(bundle.use_case.generate_existing_preview(reading_id, user.id))
        )
        try:
            await self._reveal_spread(message, state, reading_id, bundle, user.id)
        finally:
            outcome = await generation
        if outcome is None:
            await state.clear()
            await self._answer_unavailable(message, state)
            return
        await self._deliver(
            message,
            state,
            outcome,
            bundle,
            user.id,
            continuation_story_id=story_id,
        )

    async def _generated(
        self,
        generation: Awaitable[PersonaPreviewOutcome],
    ) -> PersonaPreviewOutcome | None:
        """A reading whose frozen contract cannot be read back is unavailable, not a crash.

        Generating an existing preview now reads the spread frozen on the Reading, so it
        can fail on a row drafted by an older deployment during a rolling restart. Every
        caller here is a Telegram handler: the user has to reach the unavailable screen
        instead of an exception that leaves the chat silent — and in the unlock path,
        silent after credits have already been spent.
        """

        try:
            return await generation
        except (LookupError, ValueError):
            logger.warning("reading_contract_unavailable persona=%s", self._flow.persona_code)
            return None

    async def _reveal_spread(
        self,
        message: Message,
        state: FSMContext,
        reading_id: UUID,
        bundle: PersonaReadingBundle,
        user_id: UUID,
    ) -> None:
        """Turn the symbols already drawn into the moment the user is waiting through.

        Nothing here is invented or predicted: the draw is seeded from `reading_id` and
        laid out by the spread frozen on the Reading, so these are the same symbols the
        interpretation will explain, in the same order. A persona that reasons in words
        has no symbols and simply waits.

        The reveal is decoration. If Telegram refuses an edit — or the frozen contract
        cannot be read back — the reading still arrives, so a failure is logged rather
        than raised.
        """

        try:
            symbols = await bundle.use_case.draw_symbols(reading_id, user_id)
        except (LookupError, ValueError):
            logger.info("symbol_reveal_skipped persona=%s", self._flow.persona_code)
            return
        try:
            for revealed in range(1, len(symbols) + 1):
                await asyncio.sleep(bundle.reveal_seconds)
                await show_screen(
                    message,
                    Scene.GENERATING,
                    render_reveal(self._flow.copy, symbols, revealed),
                    state=state,
                    # The card just turned over becomes the screen. Without a deck this is
                    # None and the waiting illustration stays, which is the older reveal.
                    art=card_art(symbols[revealed - 1].symbol.symbol_id),
                )
        except TelegramAPIError:
            logger.info("symbol_reveal_interrupted persona=%s", self._flow.persona_code)

    async def _regenerate(
        self,
        callback: CallbackQuery,
        state: FSMContext,
        onboarding: OnboardingService,
        persona_readings: PersonaReadings,
        *,
        prefix: str,
        notice: str,
        notice_scene: Scene,
    ) -> None:
        if not isinstance(callback.message, Message):
            return
        user = await onboarding.current_user(callback.from_user.id)
        if user is None:
            await state.clear()
            await callback.message.answer(NOT_ONBOARDED)
            return
        reading_id = _reading_id(callback.data, prefix)
        if reading_id is None:
            await self._answer_unavailable(callback.message, state)
            return
        bundle = persona_readings[self._flow.persona_code]
        await state.set_state(self._flow.states.generating)
        await show_screen(callback.message, notice_scene, notice, state=state)
        await show_thinking(callback.message)
        outcome = await self._generated(
            bundle.use_case.generate_existing_preview(reading_id, user.id)
        )
        if outcome is None:
            await self._answer_unavailable(callback.message, state)
            return
        await self._deliver(callback.message, state, outcome, bundle, user.id)

    async def _deliver(
        self,
        message: Message,
        state: FSMContext,
        outcome: PersonaPreviewOutcome,
        bundle: PersonaReadingBundle,
        user_id: UUID,
        *,
        continuation_story_id: UUID | None = None,
    ) -> None:
        await state.clear()
        if _is_complete(outcome):
            if outcome.visibility is ReadingPreviewVisibility.FULL:
                await self._send_full(
                    message,
                    state,
                    outcome,
                    bundle,
                    user_id,
                    continuation_story_id=continuation_story_id,
                )
                return
            if outcome.visibility is ReadingPreviewVisibility.PREVIEW:
                await _send_chunks(
                    message,
                    state,
                    render_preview(outcome, self._flow.copy),
                    target_story_keyboard(
                        self._flow.result_keyboard(
                            outcome.reading_id, bundle.full_price_label, action=outcome.action
                        ),
                        continuation_story_id,
                        outcome.reading_id,
                    ),
                    Scene.PREVIEW,
                    reading_id=outcome.reading_id,
                    free_preview=(user_id, outcome.free_preview_variant),
                )
                return
            await _send_chunks(
                message,
                state,
                render_micro_preview(outcome, self._flow.copy),
                target_story_keyboard(
                    self._flow.result_keyboard(
                        outcome.reading_id, bundle.full_price_label, action=outcome.action
                    ),
                    continuation_story_id,
                    outcome.reading_id,
                ),
                Scene.PREVIEW_ALREADY_USED,
                reading_id=outcome.reading_id,
            )
            return

        status = outcome.generation.status
        if status is ReadingGenerationStatus.ALREADY_PROCESSING:
            await show_screen(
                message,
                Scene.GENERATION_IN_PROGRESS,
                self._flow.texts.already_processing,
                state=state,
                reply_markup=self._flow.retry_keyboard(outcome.reading_id),
            )
            return
        if status is ReadingGenerationStatus.FAILED:
            await show_screen(
                message,
                Scene.GENERATION_FAILED,
                self._flow.texts.failed,
                state=state,
                reply_markup=self._flow.retry_keyboard(outcome.reading_id),
            )
            return
        await self._answer_unavailable(message, state)
        logger.warning(
            "persona_delivery_unavailable persona=%s reading_id=%s status=%s",
            self._flow.persona_code,
            outcome.reading_id,
            status.value,
        )

    async def _send_full(
        self,
        message: Message,
        state: FSMContext,
        outcome: PersonaPreviewOutcome,
        bundle: PersonaReadingBundle,
        user_id: UUID,
        *,
        continuation_story_id: UUID | None = None,
    ) -> None:
        try:
            offer_memory = await bundle.memory.should_offer_consent(user_id)
        except Exception:
            logger.warning("memory_offer_check_failed", exc_info=True)
            offer_memory = False
        await _send_chunks(
            message,
            state,
            render_full(outcome, self._flow.copy),
            target_story_keyboard(
                self._flow.full_result_keyboard(outcome.reading_id, outcome.session),
                continuation_story_id,
                outcome.reading_id,
            ),
            Scene.FULL_READING,
            reading_id=outcome.reading_id,
            paid_user_id=user_id,
        )
        if offer_memory:
            # This optional screen must not cause the inbox to retry a delivered reading.
            try:
                await show_screen(
                    message,
                    Scene.MEMORY_DISABLED,
                    texts.MEMORY_CONSENT_OFFER,
                    state=state,
                    reply_markup=memory_disabled_keyboard(),
                )
            except Exception:
                logger.warning("paid_reading_memory_offer_failed")

    async def _answer_unavailable(self, message: Message, state: FSMContext) -> None:
        await show_screen(
            message,
            Scene.GENERATION_FAILED,
            self._flow.texts.unavailable,
            state=state,
            reply_markup=self._flow.result_keyboard(),
        )

    @property
    def _entry_scene(self) -> Scene:
        return {
            "tarot_reader": Scene.TAROT_ENTRY,
            "love_oracle": Scene.LOVE_ENTRY,
            "mystical_psychologist": Scene.PSYCHOLOGIST_ENTRY,
        }[self._flow.persona_code]


def _is_complete(outcome: PersonaPreviewOutcome) -> bool:
    return (
        outcome.generation.status is ReadingGenerationStatus.COMPLETED
        and outcome.generation.result is not None
    )


async def _send_chunks(
    message: Message,
    state: FSMContext,
    chunks: tuple[str, ...],
    markup: InlineKeyboardMarkup,
    scene: Scene,
    *,
    reading_id: UUID,
    paid_user_id: UUID | None = None,
    free_preview: tuple[UUID, FreePreviewVariant] | None = None,
) -> None:
    """Deliver a reading as an artifact: never edited away, keyboard on the last chunk.

    Retiring the screen pointer afterwards is what keeps the next navigation screen below
    the reading instead of silently overwriting the step above it.
    """

    for index, chunk in enumerate(chunks):
        reply_markup = markup if index == len(chunks) - 1 else None
        if index == 0:
            await answer_scene(message, scene, chunk, reply_markup=reply_markup)
        else:
            await message.answer(chunk, reply_markup=reply_markup)
    if not chunks:
        await forget_screen(state)
        return
    if free_preview is not None:
        record_free_answer_delivered(reading_id, *free_preview)
    if paid_user_id is not None:
        record_full_answer_delivered(reading_id, paid_user_id)
        await mark_full_delivered(state, reading_id)
    # Telegram accepted every part. Retrying the inbox event would duplicate the reading.
    try:
        await forget_screen(state)
    except Exception:
        if paid_user_id is not None:
            logger.warning("paid_reading_screen_cleanup_failed")
        else:
            logger.warning("preview_screen_cleanup_failed")
    await mark_reading_displayed(state, reading_id)


def _reading_id(data: str | None, prefix: str) -> UUID | None:
    try:
        return UUID((data or "").removeprefix(prefix))
    except ValueError:
        return None


def _bounded_text(message: Message, *, maximum: int) -> str | None:
    if message.text is None:
        return None
    value = message.text.strip()
    if not value or len(value) > maximum:
        return None
    return value
