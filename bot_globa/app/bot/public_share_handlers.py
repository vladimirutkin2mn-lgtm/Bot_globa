"""Public, privacy-safe share paths for Numa's free audience.

The daily share contains only the common date/theme already shown to every user. Referral
links carry a campaign code only: no sender, recipient, Telegram, reading or birth data.
This router also wraps the existing paid-insight landing so recipient acquisition is
recorded in the same typed Numa funnel without duplicating its UI behavior.
"""

import logging
from datetime import date
from urllib.parse import quote, urlencode
from uuid import UUID, uuid5

from aiogram import Bot, F, Router
from aiogram.exceptions import TelegramAPIError
from aiogram.filters import CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InlineQuery,
    InlineQueryResultPhoto,
    Message,
    SwitchInlineQueryChosenChat,
)

from app.bot.daily_keyboards import DAILY_SHARE_CALLBACK
from app.bot.reading_share_handlers import (
    SHARE_ENTRY_PAYLOAD,
    SHARE_RENDERER_VERSION,
    open_share_referral,
)
from app.bot.scene_media import Scene
from app.bot.screen import show_screen
from app.config import get_settings
from app.providers.numa_product_analytics import ProductFlow, ProductFunnelEvent, ProductSource
from app.services.daily_horoscope_snapshot import DailyShareThemeReader
from app.services.daily_share_card import (
    DAILY_SHARE_V9_ROUTE,
    DAILY_SHARE_V9_THUMBNAIL_ROUTE,
    daily_share_card_theme,
    daily_share_theme_hash,
    supported_daily_share_date,
)
from app.services.numa_product_analytics import NumaProductAnalytics, ProductAttribution
from app.services.onboarding import OnboardingService, TelegramIdentity

logger = logging.getLogger(__name__)

router = Router(name="public-share")
insight_entry_router = Router(name="shared-insight-entry")

DAILY_SHARE_ENTRY_PAYLOAD = "share_day"
DAILY_SHARE_FORMAT = "daily_public_inline_card_v4"
DAILY_SHARE_SCENARIO = "daily_public_share_v4"
# The previous key could already be taken after an unsuccessful Telegram call.
DAILY_SHARE_CAMPAIGN = "daily_landing_ack_v1"
PERSONAL_SHARE_CAMPAIGN = "personal_insight_card_v1"
DAILY_SHARE_CONFIRM_CALLBACK = "pubshare:daily:confirm"
DAILY_SHARE_MEDIA_PATH_TEMPLATE = "/public/share/numa-daily-v8/{forecast_date}.jpg"
DAILY_SHARE_THUMBNAIL_PATH_TEMPLATE = "/public/share/numa-daily-v8/{forecast_date}-thumb.jpg"
DAILY_SHARE_TITLE_PREFIX = "Гороскоп на сегодня · "
DAILY_SHARE_INLINE_PREFIX = "daily-v9:"
DAILY_SHARE_V8_INLINE_PREFIX = "daily-v8:"
DAILY_SHARE_PREVIOUS_INLINE_PREFIX = "daily-v7:"
DAILY_SHARE_V6_INLINE_PREFIX = "daily-v6:"
DAILY_SHARE_V5_INLINE_PREFIX = "daily-v5:"
DAILY_SHARE_LEGACY_INLINE_PREFIX = "daily:"
DAILY_SHARE_INLINE_CAPTION = "Тема дня из Numa ✨"

# Preview/confirmation parsing stays for already-rendered old messages. New share taps use
# the privacy-safe fast path below and open the chat chooser directly.
DAILY_SHARE_PREVIEW_PREFIX = "📤 Перед отправкой проверьте текст:\n\n"
DAILY_SHARE_PREVIEW_SUFFIX = (
    "\n\nПосле подтверждения Numa откроет выбор чата и отправит туда только общую карточку дня. "
    "Личный профиль, история и ваши вопросы не добавятся."
)
DAILY_SHARE_READY = "Карточка готова. Нажмите «Выбрать чат», выберите получателя и отправьте фото."
DAILY_SHARE_UNAVAILABLE = (
    "Не получилось подготовить тему дня. Откройте гороскоп и попробуйте ещё раз."
)
DAILY_SHARE_INLINE_DISABLED = (
    "Чтобы отправлять карточку как фото, для Numa нужно включить inline mode в BotFather."
)
DAILY_SHARE_LANDING = (
    "🌙 <b>Вам прислали тему дня из Numa</b>\n\n"
    "Тема в карточке общая для всех знаков. Здесь можно открыть свой прогноз на сегодня. "
    "Если знак ещё не выбран, Numa предложит выбрать его."
)


def render_daily_public_share(source_text: str) -> str:
    """Keep only the public date and common theme, even from a sign-specific message."""

    lines = [line.strip() for line in source_text.splitlines() if line.strip()]
    title = next((line for line in lines if line.startswith(DAILY_SHARE_TITLE_PREFIX)), None)
    theme = next((line for line in lines if line.startswith("🌙 Тема дня: ")), None)
    if title is None or theme is None:
        raise ValueError("daily public share source is not a rendered daily horoscope")
    return f"{title}\n{theme}\n\n— Numa"


def render_daily_share_preview(public_text: str) -> str:
    """Render a legacy confirmation screen for already-created preview messages."""

    if not public_text.strip():
        raise ValueError("daily public share text is empty")
    return f"{DAILY_SHARE_PREVIEW_PREFIX}{public_text}{DAILY_SHARE_PREVIEW_SUFFIX}"


def extract_confirmed_daily_share(preview_text: str) -> str:
    """Recover only text that was explicitly shown by an old confirmation screen."""

    if not preview_text.startswith(DAILY_SHARE_PREVIEW_PREFIX) or not preview_text.endswith(
        DAILY_SHARE_PREVIEW_SUFFIX
    ):
        raise ValueError("daily share confirmation is not a known preview")
    public_text = preview_text[len(DAILY_SHARE_PREVIEW_PREFIX) : -len(DAILY_SHARE_PREVIEW_SUFFIX)]
    if not public_text.strip():
        raise ValueError("daily share confirmation is empty")
    return public_text


def extract_daily_share_date(public_text: str) -> date:
    """Recover the forecast date that was visible on the confirmed public excerpt."""

    lines = [line.strip() for line in public_text.splitlines() if line.strip()]
    title = next((line for line in lines if line.startswith(DAILY_SHARE_TITLE_PREFIX)), None)
    if title is None:
        raise ValueError("daily public share is missing forecast date")
    raw_date = title.removeprefix(DAILY_SHARE_TITLE_PREFIX).strip()
    try:
        day_text, month_text, year_text = raw_date.split(".")
        return date(int(year_text), int(month_text), int(day_text))
    except ValueError as exc:
        raise ValueError("daily public share contains invalid forecast date") from exc


def render_daily_share_message(public_text: str, referral: str) -> str:
    """Add the stable Numa CTA and aggregate referral to the confirmed public excerpt."""

    return f"{public_text}\n\nОстальное — в Numa ✨\n{referral}"


def _daily_share_asset_url(
    public_base_url: str, forecast_date: date, template: str, theme_hash: str | None = None
) -> str:
    base_url = public_base_url.strip().rstrip("/")
    if not base_url.startswith(("http://", "https://")):
        raise ValueError("public base URL must be HTTP(S)")
    path = template.format(forecast_date=forecast_date.isoformat(), theme_hash=theme_hash)
    return f"{base_url}{path}"


def build_daily_share_media_url(public_base_url: str, forecast_date: date) -> str:
    """Build the legacy deterministic image URL for one forecast date."""

    return _daily_share_asset_url(public_base_url, forecast_date, DAILY_SHARE_MEDIA_PATH_TEMPLATE)


def build_daily_share_thumbnail_url(public_base_url: str, forecast_date: date) -> str:
    """Build the dedicated small thumbnail URL used by Telegram inline results."""

    return _daily_share_asset_url(
        public_base_url, forecast_date, DAILY_SHARE_THUMBNAIL_PATH_TEMPLATE
    )


def build_daily_share_inline_query(public_text: str) -> str:
    """Encode only the public forecast date into the versioned inline query."""

    return f"{DAILY_SHARE_INLINE_PREFIX}{extract_daily_share_date(public_text).isoformat()}"


def parse_daily_share_inline_query(query: str) -> date | None:
    """Parse current and legacy privacy-safe daily inline queries."""

    if query.startswith(DAILY_SHARE_INLINE_PREFIX):
        raw_date = query.removeprefix(DAILY_SHARE_INLINE_PREFIX).strip()
    elif query.startswith(DAILY_SHARE_V8_INLINE_PREFIX):
        raw_date = query.removeprefix(DAILY_SHARE_V8_INLINE_PREFIX).strip()
    elif query.startswith(DAILY_SHARE_PREVIOUS_INLINE_PREFIX):
        raw_date = query.removeprefix(DAILY_SHARE_PREVIOUS_INLINE_PREFIX).strip()
    elif query.startswith(DAILY_SHARE_V6_INLINE_PREFIX):
        raw_date = query.removeprefix(DAILY_SHARE_V6_INLINE_PREFIX).strip()
    elif query.startswith(DAILY_SHARE_V5_INLINE_PREFIX):
        raw_date = query.removeprefix(DAILY_SHARE_V5_INLINE_PREFIX).strip()
    elif query.startswith(DAILY_SHARE_LEGACY_INLINE_PREFIX):
        raw_date = query.removeprefix(DAILY_SHARE_LEGACY_INLINE_PREFIX).strip()
    else:
        return None
    try:
        day = date.fromisoformat(raw_date)
        return day if supported_daily_share_date(day) else None
    except ValueError:
        return None


def build_daily_inline_result(
    bot_username: str,
    public_base_url: str,
    forecast_date: date,
    theme: str | None = None,
) -> InlineQueryResultPhoto:
    """Build the actual photo result Telegram inserts into the chosen chat."""

    username = bot_username.removeprefix("@").strip()
    if not username:
        raise ValueError("bot username is required for sharing")
    if theme is None:
        theme = daily_share_card_theme(forecast_date)
        result_id = f"daily-v8-{forecast_date.isoformat()}"
        media_url = build_daily_share_media_url(public_base_url, forecast_date)
        thumbnail_url = build_daily_share_thumbnail_url(public_base_url, forecast_date)
    else:
        theme_hash = daily_share_theme_hash(theme)
        result_id = f"daily-v9-{forecast_date.isoformat()}-{theme_hash}"
        media_url = _daily_share_asset_url(
            public_base_url, forecast_date, DAILY_SHARE_V9_ROUTE, theme_hash
        )
        thumbnail_url = _daily_share_asset_url(
            public_base_url, forecast_date, DAILY_SHARE_V9_THUMBNAIL_ROUTE, theme_hash
        )
    referral = f"https://t.me/{username}?start={DAILY_SHARE_ENTRY_PAYLOAD}"
    return InlineQueryResultPhoto(
        id=result_id,
        photo_url=media_url,
        thumbnail_url=thumbnail_url,
        photo_width=1200,
        photo_height=1200,
        title=f"Гороскоп на сегодня · {forecast_date.strftime('%d.%m.%Y')}",
        description=theme,
        caption=DAILY_SHARE_INLINE_CAPTION,
        reply_markup=InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    InlineKeyboardButton(
                        text="✨ Открыть свой прогноз",
                        url=referral,
                    )
                ]
            ]
        ),
    )


def daily_share_ready_keyboard(public_text: str) -> InlineKeyboardMarkup:
    """Open Telegram's chosen-chat inline picker for the public day card."""

    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="📤 Выбрать чат",
                    switch_inline_query_chosen_chat=SwitchInlineQueryChosenChat(
                        query=build_daily_share_inline_query(public_text),
                        allow_user_chats=True,
                        allow_bot_chats=False,
                        allow_group_chats=True,
                        allow_channel_chats=True,
                    ),
                )
            ],
            [InlineKeyboardButton(text="← К гороскопу", callback_data="menu:daily")],
        ]
    )


def prepare_daily_share(source_text: str) -> tuple[str, InlineKeyboardMarkup]:
    """Strip the source to public fields and prepare the chooser in one user action."""

    public_text = render_daily_public_share(source_text)
    return public_text, daily_share_ready_keyboard(public_text)


def build_daily_telegram_share_url_from_public_text(
    bot_username: str,
    public_text: str,
    public_base_url: str | None = None,
) -> str:
    """Build the legacy URL/text share flow retained for backwards-compatible tests."""

    username = bot_username.removeprefix("@").strip()
    if not username:
        raise ValueError("bot username is required for sharing")
    if not public_text.strip():
        raise ValueError("public text is required for sharing")
    referral = f"https://t.me/{username}?start={DAILY_SHARE_ENTRY_PAYLOAD}"
    if public_base_url is None:
        url = referral
        text = public_text
    else:
        forecast_date = extract_daily_share_date(public_text)
        url = build_daily_share_media_url(public_base_url, forecast_date)
        text = render_daily_share_message(public_text, referral)
    return "https://t.me/share/url?" + urlencode(
        {"url": url, "text": text},
        quote_via=quote,
    )


def build_daily_telegram_share_url(bot_username: str, source_text: str) -> str:
    """Build the legacy aggregate daily referral with no user or reading identifier."""

    return build_daily_telegram_share_url_from_public_text(
        bot_username,
        render_daily_public_share(source_text),
    )


def daily_share_preview_keyboard() -> InlineKeyboardMarkup:
    """Keep stale confirmation messages actionable after the fast-path rollout."""

    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="✅ Подтвердить текст",
                    callback_data=DAILY_SHARE_CONFIRM_CALLBACK,
                )
            ],
            [InlineKeyboardButton(text="← К гороскопу", callback_data="menu:daily")],
        ]
    )


def daily_share_landing_keyboard() -> InlineKeyboardMarkup:
    """Take a recipient into the scenario they were actually shown."""

    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="☀️ Прогноз на сегодня", callback_data="menu:daily")],
            [InlineKeyboardButton(text="← В главное меню", callback_data="menu:home")],
        ]
    )


@router.callback_query(F.data == DAILY_SHARE_CALLBACK)
async def share_daily_public_card(
    callback: CallbackQuery,
    bot: Bot,
    onboarding: OnboardingService,
    numa_product_analytics: NumaProductAnalytics,
) -> None:
    """Open the chooser immediately because the day card contains only public date/theme."""

    if not isinstance(callback.message, Message):
        await callback.answer()
        return
    source_text = callback.message.text or callback.message.caption or ""
    try:
        public_text, ready_keyboard = prepare_daily_share(source_text)
        bot_user = await bot.get_me()
        if not bot_user.username:
            raise ValueError("bot username is unavailable")
        if not bot_user.supports_inline_queries:
            await callback.answer(DAILY_SHARE_INLINE_DISABLED, show_alert=True)
            return
    except TelegramAPIError:
        await callback.answer("Не получилось подготовить карточку.", show_alert=True)
        return
    except ValueError:
        await callback.answer()
        await callback.message.answer(DAILY_SHARE_UNAVAILABLE)
        return

    await callback.answer("Карточка готова")
    user = await onboarding.current_user(callback.from_user.id)
    if user is not None:
        await _track_share_intent(numa_product_analytics, user.id, public_text)
    await callback.message.answer(DAILY_SHARE_READY, reply_markup=ready_keyboard)


@router.callback_query(F.data == DAILY_SHARE_CONFIRM_CALLBACK)
async def confirm_daily_public_card(
    callback: CallbackQuery,
    bot: Bot,
    onboarding: OnboardingService,
    numa_product_analytics: NumaProductAnalytics,
) -> None:
    """Keep old preview messages functional after new shares switch to the fast path."""

    if not isinstance(callback.message, Message):
        await callback.answer()
        return
    try:
        public_text = extract_confirmed_daily_share(callback.message.text or "")
        bot_user = await bot.get_me()
        if not bot_user.username:
            raise ValueError("bot username is unavailable")
        if not bot_user.supports_inline_queries:
            await callback.answer(DAILY_SHARE_INLINE_DISABLED, show_alert=True)
            return
        ready_keyboard = daily_share_ready_keyboard(public_text)
    except (TelegramAPIError, ValueError):
        await callback.answer("Не получилось подтвердить этот текст.", show_alert=True)
        return

    await callback.answer("Текст подтверждён")
    user = await onboarding.current_user(callback.from_user.id)
    if user is not None:
        await _track_share_intent(numa_product_analytics, user.id, public_text)

    await callback.message.answer(
        DAILY_SHARE_READY,
        reply_markup=ready_keyboard,
    )


@router.inline_query(F.query.startswith("daily"))
async def answer_daily_share_inline(
    query: InlineQuery, bot: Bot, daily_share_themes: DailyShareThemeReader
) -> None:
    """Return one public daily card as an actual Telegram photo result."""

    forecast_date = parse_daily_share_inline_query(query.query)
    if forecast_date is None:
        await query.answer([], cache_time=0, is_personal=True)
        return
    try:
        theme = await daily_share_themes.get(forecast_date)
    except Exception:
        logger.warning("numa_daily_share_snapshot_read_failed")
        await query.answer([], cache_time=0, is_personal=True)
        return
    try:
        bot_user = await bot.get_me()
        if not bot_user.username:
            raise ValueError("bot username is unavailable")
        result = build_daily_inline_result(
            bot_user.username,
            get_settings().payment_public_base_url,
            forecast_date,
            theme,
        )
    except (TelegramAPIError, ValueError, OverflowError):
        logger.warning("numa_daily_share_inline_failed")
        await query.answer([], cache_time=0, is_personal=True)
        return

    # The query contains only a date and may outlive publication or correction of a snapshot.
    await query.answer([result], cache_time=60, is_personal=False)


@insight_entry_router.message(
    CommandStart(deep_link=True, magic=F.args == DAILY_SHARE_ENTRY_PAYLOAD)
)
async def open_daily_share_referral(
    message: Message,
    state: FSMContext,
    onboarding: OnboardingService,
    numa_product_analytics: NumaProductAnalytics,
) -> None:
    """Land a daily-card recipient and record aggregate acquisition only."""

    if (
        message.bot is None
        or message.from_user is None
        or message.chat.type != "private"
        or message.chat.id != message.from_user.id
    ):
        return
    user, _ = await onboarding.start(_telegram_identity(message))
    await show_screen(
        message,
        Scene.MAIN_MENU,
        DAILY_SHARE_LANDING,
        reply_markup=daily_share_landing_keyboard(),
        state=state,
    )
    await state.clear()
    await _track_recipient_entry(
        numa_product_analytics,
        user.id,
        flow=ProductFlow.DAILY,
        source=ProductSource.SHARED_DAILY,
        scenario_version=DAILY_SHARE_SCENARIO,
        campaign_code=DAILY_SHARE_CAMPAIGN,
    )


@insight_entry_router.message(CommandStart(deep_link=True, magic=F.args == SHARE_ENTRY_PAYLOAD))
async def open_paid_share_referral_with_attribution(
    message: Message,
    state: FSMContext,
    onboarding: OnboardingService,
    numa_product_analytics: NumaProductAnalytics,
) -> None:
    """Reuse the paid-share landing and add the typed recipient-entry event around it."""

    recipient_id = await open_share_referral(message, state, onboarding)
    if recipient_id is None:
        return
    await _track_recipient_entry(
        numa_product_analytics,
        recipient_id,
        flow=ProductFlow.PERSONAL,
        source=ProductSource.SHARED_INSIGHT,
        scenario_version=SHARE_RENDERER_VERSION,
        campaign_code=PERSONAL_SHARE_CAMPAIGN,
    )


async def _track_share_intent(
    analytics: NumaProductAnalytics,
    user_id: UUID,
    public_text: str,
) -> None:
    entity_id = uuid5(user_id, f"daily-share:{public_text}")
    try:
        await analytics.track(
            user_id=user_id,
            entity_id=entity_id,
            event=ProductFunnelEvent.SHARE_INTENT,
            attribution=ProductAttribution(
                flow=ProductFlow.DAILY,
                source=ProductSource.DAILY_HOROSCOPE,
                scenario_version=DAILY_SHARE_SCENARIO,
            ),
            properties={"share_format": DAILY_SHARE_FORMAT},
        )
    except Exception:
        logger.warning("numa_daily_share_analytics_failed event=share_intent")


async def _track_recipient_entry(
    analytics: NumaProductAnalytics,
    user_id: UUID,
    *,
    flow: ProductFlow,
    source: ProductSource,
    scenario_version: str,
    campaign_code: str,
) -> None:
    entity_id = uuid5(user_id, f"share-recipient:{campaign_code}")
    try:
        await analytics.track(
            user_id=user_id,
            entity_id=entity_id,
            event=ProductFunnelEvent.RECIPIENT_ENTRY,
            attribution=ProductAttribution(
                flow=flow,
                source=source,
                scenario_version=scenario_version,
            ),
            properties={"campaign_code": campaign_code},
        )
    except Exception:
        logger.warning("numa_share_analytics_failed event=recipient_entry source=%s", source.value)


def _telegram_identity(message: Message) -> TelegramIdentity:
    telegram_user = message.from_user
    if telegram_user is None:
        raise ValueError("share referral requires a Telegram user")
    return TelegramIdentity(
        telegram_user_id=telegram_user.id,
        username=telegram_user.username,
        first_name=telegram_user.first_name,
        language=telegram_user.language_code,
    )
