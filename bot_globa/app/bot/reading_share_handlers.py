"""Privacy-safe sharing for a paid personal reading.

Only fixed public copy can leave the private reading flow. The model card is
validated solely for eligibility. Public URLs contain an aggregate marker only, and IDs stay
inside owner-gated Telegram callbacks and never enter product analytics metadata.
"""

import json
import logging
from html import escape
from urllib.parse import urlencode
from uuid import UUID

from aiogram import Bot, F, Router
from aiogram.enums import ChatType
from aiogram.exceptions import TelegramAPIError
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message
from pydantic import ValidationError

from app.bot.scene_media import Scene
from app.bot.screen import show_screen
from app.bot.states import IntakeStates, OnboardingStates
from app.domain.horoscope import AstrologyReadingResult
from app.domain.reading_result import ReadingResult, ShareCardPayload
from app.providers.analytics import OracleProductEvent
from app.services.horoscope_storage import InvalidStoredHoroscopeError, deserialize_horoscope
from app.services.onboarding import OnboardingService, OnboardingStep, TelegramIdentity
from app.services.oracle_product_analytics import OracleProductAnalytics
from app.services.oracle_safety_boundary import OracleShareSanitizer
from app.services.reading_history import ReadingHistoryService
from app.services.reading_service import ReadingService

logger = logging.getLogger(__name__)

router = Router(name="reading-share")

SHARE_NAMESPACE = "rfs"
SHARE_FORMAT = "insight_card_v1"
SHARE_RENDERER_VERSION = "personal_share_v3"
SHARE_ENTRY_PAYLOAD = "share"
SHARE_INTAKE_KEY = "shared_insight_entry"
SHARE_PREVIEW_PREFIX = f"{SHARE_NAMESPACE}:preview:"
_LEGACY_CONFIRM_PREFIX = f"{SHARE_NAMESPACE}:confirm:"
SHARE_CONFIRM_PREFIX = f"{_LEGACY_CONFIRM_PREFIX}v3:"
MAX_PUBLIC_SHARE_LENGTH = 470

SHARE_PROMPT = (
    "✨ Хотите поделиться с другом? Numa подготовила отдельную карточку с вопросом "
    "для размышления. В ней нет текста вашего разбора."
)
SHARE_LANDING = (
    "✨ <b>Вам прислали карточку Numa</b>\n\n"
    "Что сейчас волнует вас? Напишите свой вопрос одним сообщением прямо здесь. "
    "Numa подберёт подходящий разбор."
)
SHARE_PREVIEW_INTRO = (
    "✨ Карточка для друга\n\n"
    "Вместе с карточкой уйдёт ссылка на Numa. После подтверждения вы сами выберете чат.\n\n"
)
SHARE_READY = "Карточка готова. Нажмите «Выбрать чат» — Telegram откроет меню отправки."
SHARE_UNAVAILABLE = "Эту карточку нельзя отправить. Ваши разборы доступны в разделе «Мои разборы»."


def share_offer_keyboard(reading_id: UUID) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="✨ Показать карточку",
                    callback_data=f"{SHARE_PREVIEW_PREFIX}{reading_id}",
                )
            ],
            [InlineKeyboardButton(text="← К моим разборам", callback_data="menu:readings")],
        ]
    )


async def open_share_referral(
    message: Message,
    state: FSMContext,
    onboarding: OnboardingService,
) -> UUID | None:
    """Start the recipient's own intake. No sender or reading identifier is needed."""

    if (
        message.bot is None
        or message.from_user is None
        or message.chat.type != ChatType.PRIVATE
        or message.chat.id != message.from_user.id
    ):
        return None
    telegram_user = message.from_user
    recipient, step = await onboarding.start(
        TelegramIdentity(
            telegram_user_id=telegram_user.id,
            username=telegram_user.username,
            first_name=telegram_user.first_name,
            language=telegram_user.language_code,
        )
    )
    await show_screen(
        message,
        Scene.QUESTION,
        SHARE_LANDING,
        reply_markup=InlineKeyboardMarkup(
            inline_keyboard=[
                [InlineKeyboardButton(text="← В главное меню", callback_data="menu:home")]
            ]
        ),
        state=state,
    )
    logger.info(
        "share_referral_started share_format=%s renderer_version=%s",
        SHARE_FORMAT,
        SHARE_RENDERER_VERSION,
    )
    await state.clear()
    await state.set_data({SHARE_INTAKE_KEY: True})
    # Use the same encrypted, safety-checked draft as the ordinary first question.
    await state.set_state(
        IntakeStates.waiting_for_conversation
        if step is OnboardingStep.COMPLETE
        else OnboardingStates.waiting_for_consent
    )
    return recipient.id


@router.callback_query(F.data.startswith(SHARE_PREVIEW_PREFIX))
async def preview_reading_share(
    callback: CallbackQuery,
    onboarding: OnboardingService,
    reading_history: ReadingHistoryService,
    reading_service: ReadingService,
    oracle_analytics: OracleProductAnalytics,
) -> None:
    """Show the exact public payload before the user is offered a share action."""

    await callback.answer()
    if not isinstance(callback.message, Message) or callback.message.chat.type != ChatType.PRIVATE:
        return
    reading_id = _reading_id(callback.data, SHARE_PREVIEW_PREFIX)
    user = await onboarding.current_user(callback.from_user.id)
    if reading_id is None or user is None:
        await callback.message.answer(SHARE_UNAVAILABLE)
        return
    card = await _owned_share_card(user.id, reading_id, reading_history, reading_service)
    if card is None:
        await callback.message.answer(SHARE_UNAVAILABLE)
        return
    await oracle_analytics.track(
        user.id,
        OracleProductEvent.SHARE_PREVIEWED,
        {
            "share_format": SHARE_FORMAT,
            "renderer_version": SHARE_RENDERER_VERSION,
        },
    )
    await callback.message.answer(
        render_share_preview(card),
        reply_markup=share_preview_keyboard(reading_id),
    )


@router.callback_query(F.data.startswith(_LEGACY_CONFIRM_PREFIX))
async def confirm_reading_share(
    callback: CallbackQuery,
    bot: Bot,
    onboarding: OnboardingService,
    reading_history: ReadingHistoryService,
    reading_service: ReadingService,
    oracle_analytics: OracleProductAnalytics,
) -> None:
    """Record explicit share intent and hand off to Telegram's native share picker."""

    await callback.answer()
    if not isinstance(callback.message, Message) or callback.message.chat.type != ChatType.PRIVATE:
        return
    current = (callback.data or "").startswith(SHARE_CONFIRM_PREFIX)
    prefix = SHARE_CONFIRM_PREFIX if current else _LEGACY_CONFIRM_PREFIX
    reading_id = _reading_id(callback.data, prefix)
    user = await onboarding.current_user(callback.from_user.id)
    if reading_id is None or user is None:
        await callback.message.answer(SHARE_UNAVAILABLE)
        return
    card = await _owned_share_card(user.id, reading_id, reading_history, reading_service)
    if card is None:
        await callback.message.answer(SHARE_UNAVAILABLE)
        return
    if not current or callback.message.text != SHARE_PREVIEW_INTRO + render_public_share(card):
        # Old confirmations need fresh consent even if their visible text happens to match.
        await callback.message.answer(
            render_share_preview(card), reply_markup=share_preview_keyboard(reading_id)
        )
        return
    try:
        bot_user = await bot.get_me()
    except TelegramAPIError:
        await callback.message.answer("Не удалось открыть меню отправки. Попробуйте ещё раз.")
        return
    if not bot_user.username:
        await callback.message.answer("Не удалось открыть меню отправки. Попробуйте ещё раз.")
        return
    share_url = build_telegram_share_url(bot_user.username, card)
    await oracle_analytics.track(
        user.id,
        OracleProductEvent.SHARE_CONFIRMED,
        {
            "share_format": SHARE_FORMAT,
            "renderer_version": SHARE_RENDERER_VERSION,
        },
    )
    await callback.message.answer(
        SHARE_READY,
        reply_markup=InlineKeyboardMarkup(
            inline_keyboard=[
                [InlineKeyboardButton(text="📤 Выбрать чат", url=share_url)],
                [InlineKeyboardButton(text="← К моим разборам", callback_data="menu:readings")],
            ]
        ),
    )


def share_preview_keyboard(reading_id: UUID) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="✅ Подтвердить текст",
                    callback_data=f"{SHARE_CONFIRM_PREFIX}{reading_id}",
                )
            ],
            [InlineKeyboardButton(text="← К моим разборам", callback_data="menu:readings")],
        ]
    )


def render_share_preview(card: ShareCardPayload) -> str:
    return escape(SHARE_PREVIEW_INTRO + render_public_share(card))


def _public_card() -> ShareCardPayload:
    """No private inputs, including any generated or previously saved share fields."""

    return ShareCardPayload(
        headline="Вопрос для себя",
        short_text="Какой маленький шаг можно сделать сегодня, даже если решение ещё не принято?",
    )


def render_public_share(card: ShareCardPayload) -> str:
    """Keep older callers safe even if they pass a model payload directly."""

    del card
    public = _public_card()
    return f"✨ {public.headline}\n\n{public.short_text}\n\n— Numa"


def build_telegram_share_url(bot_username: str, card: ShareCardPayload) -> str:
    """Create an aggregate-attributed referral URL with no reading or inviter id."""

    username = bot_username.removeprefix("@").strip()
    if not username:
        raise ValueError("bot username is required for sharing")
    referral = f"https://t.me/{username}?start={SHARE_ENTRY_PAYLOAD}"
    return "https://t.me/share/url?" + urlencode(
        {
            "url": referral,
            "text": render_public_share(card),
        }
    )


async def _owned_share_card(
    user_id: UUID,
    reading_id: UUID,
    history: ReadingHistoryService,
    readings: ReadingService,
) -> ShareCardPayload | None:
    if not await history.owns_full(user_id, reading_id):
        return None
    try:
        payload = await readings.load_result(reading_id, user_id)
        if payload is None:
            return None
        card = _share_card_from_payload(payload)
        if card is None:
            return None
        source = await readings.load_source(reading_id, user_id)
        if source is None:
            # Never repopulate an expired source merely to enable sharing.
            return None
        fragments = [source.question, source.context or ""]
        OracleShareSanitizer().validate(card, private_fragments=fragments)
    except ValueError:
        # No user text, raw validation errors or private identifiers in logs.
        return None
    return _public_card()


def _share_card_from_payload(payload: dict[str, object]) -> ShareCardPayload | None:
    """Accept persisted JSON for both strict reading schemas without weakening validation."""

    if "envelope_version" in payload:
        try:
            result, facts = deserialize_horoscope(payload)
        except InvalidStoredHoroscopeError:
            return None
        return result.share_card if result.facts_digest == facts.digest() else None
    encoded = json.dumps(payload, ensure_ascii=False)
    try:
        return ReadingResult.model_validate_json(encoded).share_card
    except ValidationError:
        pass
    try:
        return AstrologyReadingResult.model_validate_json(encoded).share_card
    except ValidationError:
        return None


def _reading_id(data: str | None, prefix: str) -> UUID | None:
    value = data or ""
    if not value.startswith(prefix):
        return None
    try:
        return UUID(value.removeprefix(prefix))
    except ValueError:
        return None
