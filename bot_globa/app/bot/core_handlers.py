"""Domain-neutral Telegram onboarding, account, privacy and credit routes."""

from datetime import datetime
from secrets import token_urlsafe
from uuid import UUID
from zoneinfo import ZoneInfo

from aiogram import F, Router
from aiogram.filters import CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, Message

from app.bot import texts, work_phrase
from app.bot.consent import ensure_consent, request_consent
from app.bot.daily_horoscope import (
    MODE_CONFIRMATIONS,
    TIMEZONE_ERROR,
    TIMEZONE_PROMPT,
    render_compact_daily_horoscope,
    render_daily_horoscope,
    render_daily_settings,
    render_timezone_saved,
)
from app.bot.daily_keyboards import daily_horoscope_with_sign_keyboard, daily_sign_keyboard
from app.bot.home_question import HOME_QUESTION, show_home
from app.bot.keyboards import (
    back_to_balance_keyboard,
    checkout_creating_keyboard,
    checkout_keyboard,
    checkout_unavailable_keyboard,
    consent_keyboard,
    daily_settings_keyboard,
    daily_timezone_keyboard,
    has_payment_routes,
    main_menu_keyboard,
    more_menu_keyboard,
    onboarding_intro_keyboard,
    payment_market_keyboard,
    privacy_confirmation_keyboard,
    privacy_keyboard,
    products_keyboard,
    reading_resume_callback,
    readings_menu_keyboard,
    receipt_contact_keyboard,
)
from app.bot.privacy_confirmation import (
    CONFIRM,
    STALE,
    DeletionStates,
    consume_confirmation,
    discard_confirmation,
    prepare_confirmation,
    private_owner,
)
from app.bot.scene_media import Scene
from app.bot.screen import send_artifact, show_screen
from app.bot.states import DailyHoroscopeStates, OnboardingStates, PaymentStates
from app.config import Settings
from app.domain.billing import BillingCatalog
from app.domain.daily_horoscope import (
    DEFAULT_DAILY_HOROSCOPE_TIMEZONE,
    DailyHoroscopeMode,
    DailyHoroscopePreferenceView,
    daily_horoscope_enabled,
    parse_moscow_time_difference,
)
from app.domain.natal_chart import ZodiacSign
from app.domain.reading_checkout_resume import parse_reading_resume_callback
from app.services.checkout_service import CheckoutRejectedError, CheckoutService
from app.services.credits_service import CreditsService
from app.services.daily_horoscope import DailyHoroscopePreferenceService
from app.services.data_deletion import DataDeletionOutcome, DataDeletionService
from app.services.onboarding import OnboardingService, OnboardingStep, TelegramIdentity
from app.services.payment_service import CheckoutOutcome, PaymentService
from app.services.receipt_contact import InvalidReceiptContactError, validate_receipt_contact

router = Router(name="oracle_core")
_PAYMENT_RESUME_KEY = "payment_resume_callback"
_PAYMENT_SCREEN_KEY = "payment_resume_screen"
_STARS_BINDING_KEY = "stars_reading_order"
_CHECKOUT_KEYS = (_PAYMENT_RESUME_KEY, _PAYMENT_SCREEN_KEY, _STARS_BINDING_KEY)
_CONSENT_DESTINATIONS = frozenset({"tarot", "love", "psy", "astro"})


def _identity(callback: CallbackQuery) -> TelegramIdentity:
    telegram_user = callback.from_user
    return TelegramIdentity(
        telegram_user_id=telegram_user.id,
        username=telegram_user.username,
        first_name=telegram_user.first_name,
        language=telegram_user.language_code,
    )


def _consent_destination(data: str | None, prefix: str) -> str | None:
    value = (data or "").removeprefix(prefix)
    return value if value in _CONSENT_DESTINATIONS else None


def _stored_resume(data: dict[str, object]) -> str | None:
    value = data.get(_PAYMENT_RESUME_KEY)
    target = parse_reading_resume_callback(value) if isinstance(value, str) else None
    return target.callback_data if target is not None else None


def checkout_token(data: dict[str, object], product_code: str, token: object) -> str | None:
    """A mutable FSM target alone cannot authenticate an earlier method button."""
    resume = _stored_resume(data)
    if not resume or not isinstance(token, str) or not token:
        return None
    screen = {"product": product_code, "target": resume, "token": token}
    return token if data.get(_PAYMENT_SCREEN_KEY) == screen else None


async def close_receipt_form(state: FSMContext) -> None:
    """Do not collect the next message for a checkout the owner has left."""
    if await state.get_state() == PaymentStates.waiting_for_receipt_contact.state:
        await _clear_payment_state(state, await state.get_data())


async def select_checkout_reading(
    message: Message, state: FSMContext, product_code: str, back_token: str
) -> str | None:
    """A fresh catalogue choice replaces the target. Going back only changes the method."""
    await close_receipt_form(state)
    data = await state.get_data()
    if back_token:
        return checkout_token(data, product_code, back_token)
    resume = reading_resume_callback(message.reply_markup)
    if resume is None:
        if any(key in data for key in _CHECKOUT_KEYS):
            for key in _CHECKOUT_KEYS:
                data.pop(key, None)
            await state.set_data(data)
        return None
    # Eleven URL-safe bytes leave room for the product, market and currency in 64 bytes.
    token = token_urlsafe(8)
    previous = data.get(_PAYMENT_SCREEN_KEY)
    if (
        not isinstance(previous, dict)
        or previous.get("product") != product_code
        or resume != _stored_resume(data)
    ):
        data.pop(_STARS_BINDING_KEY, None)
    data[_PAYMENT_RESUME_KEY] = resume
    data[_PAYMENT_SCREEN_KEY] = {"product": product_code, "target": resume, "token": token}
    await state.set_data(data)
    return token


async def bind_stars_order(
    state: FSMContext, product_code: str, order_id: UUID, token: str, *, reused: bool
) -> str | None:
    data = await state.get_data()
    verified = checkout_token(data, product_code, token)
    if verified is not None and not reused:
        binding = {"order": str(order_id), "target": _stored_resume(data)}
        await state.update_data({_STARS_BINDING_KEY: binding})
    elif verified is None and confirmed_stars_resume(data, order_id) is not None:
        # Telegram can show the same pending order from two screens. The receipt
        # cannot tell which invoice was paid, so require an explicit reading choice.
        data.pop(_STARS_BINDING_KEY, None)
        await state.set_data(data)
    return verified


def confirmed_stars_resume(data: dict[str, object], order_id: UUID) -> str | None:
    """Use only after payment confirmation. The callback also includes the story, if any."""
    resume = _stored_resume(data)
    if data.get(_STARS_BINDING_KEY) == {"order": str(order_id), "target": resume}:
        return resume
    return None


async def _clear_payment_state(state: FSMContext, data: dict[str, object]) -> None:
    """Drop receipt data while keeping the concrete reading the purchase should return to."""

    await state.clear()
    if _stored_resume(data) is not None:
        await state.update_data({key: data[key] for key in _CHECKOUT_KEYS if key in data})


async def _show_onboarding_step(
    message: Message,
    state: FSMContext,
    step: OnboardingStep,
    *,
    privacy_retention_days: int,
) -> None:
    if step is OnboardingStep.CONSENT:
        await state.set_state(OnboardingStates.waiting_for_consent)
        await show_screen(
            message,
            Scene.ONBOARDING_CONSENT,
            texts.CONSENT.format(days=privacy_retention_days),
            reply_markup=consent_keyboard(),
            state=state,
        )
        return
    await state.clear()
    await show_home(message, state)


@router.message(CommandStart())
async def start(
    message: Message,
    state: FSMContext,
    onboarding: OnboardingService,
    privacy_retention_days: int,
) -> None:
    """Enter the oracle product without reviving legacy relationship-analysis drafts."""

    if message.from_user is None:
        return
    telegram_user = message.from_user
    _, step = await onboarding.start(
        TelegramIdentity(
            telegram_user_id=telegram_user.id,
            username=telegram_user.username,
            first_name=telegram_user.first_name,
            language=telegram_user.language_code,
        )
    )
    if step is OnboardingStep.CONSENT:
        # CJM v2 lets a new user choose an intention before just-in-time consent.
        await state.clear()
        await state.update_data({HOME_QUESTION: True})
        await state.set_state(OnboardingStates.waiting_for_consent)
        await show_screen(
            message,
            Scene.ONBOARDING_START,
            texts.WELCOME,
            reply_markup=onboarding_intro_keyboard(),
            state=state,
        )
        return
    await _show_onboarding_step(
        message,
        state,
        step,
        privacy_retention_days=privacy_retention_days,
    )


@router.callback_query(F.data.in_({"onboarding:intro", work_phrase.HOME}))
async def continue_onboarding(
    callback: CallbackQuery, state: FSMContext, onboarding: OnboardingService
) -> None:
    if await onboarding.current_user(callback.from_user.id) is None:
        await onboarding.start(_identity(callback))
    await callback.answer()
    await state.clear()
    if isinstance(callback.message, Message):
        await show_home(callback.message, state)


@router.callback_query(F.data == "onboarding:consent")
async def accept_consent(
    callback: CallbackQuery,
    state: FSMContext,
    onboarding: OnboardingService,
    privacy_retention_days: int,
) -> None:
    if await onboarding.current_user(callback.from_user.id) is None:
        await onboarding.start(_identity(callback))
    step = await onboarding.accept_consent(callback.from_user.id)
    await callback.answer()
    if isinstance(callback.message, Message):
        await _show_onboarding_step(
            callback.message,
            state,
            step,
            privacy_retention_days=privacy_retention_days,
        )


@router.callback_query(F.data == "menu:more")
async def more_screen(callback: CallbackQuery, state: FSMContext) -> None:
    await callback.answer()
    if isinstance(callback.message, Message):
        await show_screen(
            callback.message,
            Scene.MAIN_MENU,
            texts.MORE_MENU,
            reply_markup=more_menu_keyboard(),
            state=state,
        )


@router.callback_query(F.data == "menu:readings")
async def readings_screen(callback: CallbackQuery, state: FSMContext) -> None:
    await callback.answer()
    if isinstance(callback.message, Message):
        await show_screen(
            callback.message,
            Scene.HISTORY,
            texts.READINGS_MENU,
            reply_markup=readings_menu_keyboard(),
            state=state,
        )


async def _leave_timezone_input(state: FSMContext) -> None:
    """Close the time-difference prompt without touching any other live scenario.

    The digest the worker pushes carries these buttons, so they are tapped in the middle
    of whatever the user was doing. A blanket `state.clear()` here would silently discard
    an intake question or a receipt contact the user had already typed.
    """

    if await state.get_state() == DailyHoroscopeStates.waiting_for_timezone_difference.state:
        await state.set_state(None)


async def _daily_preference(
    callback: CallbackQuery,
    onboarding: OnboardingService,
    daily_horoscopes: DailyHoroscopePreferenceService,
) -> DailyHoroscopePreferenceView:
    user = await onboarding.current_user(callback.from_user.id)
    if user is None:
        return DailyHoroscopePreferenceView(
            DailyHoroscopeMode.MORNING,
            DEFAULT_DAILY_HOROSCOPE_TIMEZONE,
            None,
        )
    return await daily_horoscopes.current(user.id)


async def _show_daily_horoscope(
    message: Message,
    state: FSMContext,
    preference: DailyHoroscopePreferenceView,
    *,
    all_signs: bool = False,
) -> None:
    today = datetime.now(ZoneInfo(preference.timezone)).date()
    text = (
        render_daily_horoscope(today)
        if all_signs or preference.zodiac_sign is None
        else render_compact_daily_horoscope(today, preference.zodiac_sign)
    )
    await send_artifact(
        message,
        Scene.DAILY_HOROSCOPE,
        text,
        reply_markup=daily_horoscope_with_sign_keyboard(
            preference.zodiac_sign, all_signs=all_signs
        ),
        state=state,
    )


@router.callback_query(F.data == "menu:daily")
async def daily_horoscope_screen(
    callback: CallbackQuery,
    state: FSMContext,
    onboarding: OnboardingService,
    daily_horoscopes: DailyHoroscopePreferenceService,
) -> None:
    await callback.answer()
    if not isinstance(callback.message, Message):
        return
    await _leave_timezone_input(state)
    preference = await _daily_preference(callback, onboarding, daily_horoscopes)
    await _show_daily_horoscope(callback.message, state, preference)


@router.callback_query(F.data == "daily:all")
async def daily_horoscope_all_signs(
    callback: CallbackQuery,
    state: FSMContext,
    onboarding: OnboardingService,
    daily_horoscopes: DailyHoroscopePreferenceService,
) -> None:
    """Expand the common digest without forgetting the user's saved sign."""

    await callback.answer()
    if not isinstance(callback.message, Message):
        return
    await _leave_timezone_input(state)
    preference = await _daily_preference(callback, onboarding, daily_horoscopes)
    await _show_daily_horoscope(callback.message, state, preference, all_signs=True)


@router.callback_query(F.data.in_({"daily:sign", "daily:pick:all"}))
async def choose_daily_horoscope_sign(
    callback: CallbackQuery,
    state: FSMContext,
    onboarding: OnboardingService,
    daily_horoscopes: DailyHoroscopePreferenceService,
) -> None:
    """Offer a solar-sign preference without collecting birth-profile data."""

    await callback.answer()
    if not isinstance(callback.message, Message):
        return
    await _leave_timezone_input(state)
    user = await onboarding.current_user(callback.from_user.id)
    if user is None:
        await callback.message.answer("Сначала отправьте /start.")
        return
    preference = await daily_horoscopes.current(user.id)
    await show_screen(
        callback.message,
        Scene.DAILY_SETTINGS,
        "Выберите свой знак\n\n"
        "Это только настройка общего гороскопа. Дата, место и время рождения не нужны.",
        reply_markup=daily_sign_keyboard(
            preference.zodiac_sign,
            from_digest=callback.data == "daily:pick:all" or preference.zodiac_sign is None,
        ),
        state=state,
    )


@router.callback_query(F.data.startswith("daily:sign:"))
async def set_daily_horoscope_sign(
    callback: CallbackQuery,
    state: FSMContext,
    onboarding: OnboardingService,
    daily_horoscopes: DailyHoroscopePreferenceService,
) -> None:
    """Persist a selected sign and immediately return to the relevant daily view."""

    await callback.answer()
    if not isinstance(callback.message, Message):
        return
    user = await onboarding.current_user(callback.from_user.id)
    if user is None:
        await callback.message.answer("Сначала отправьте /start.")
        return
    raw_sign = (callback.data or "").removeprefix("daily:sign:")
    try:
        zodiac_sign = None if raw_sign == "clear" else ZodiacSign(raw_sign)
        preference = await daily_horoscopes.set_zodiac_sign(user.id, zodiac_sign)
    except (LookupError, ValueError):
        await callback.message.answer("Не удалось сохранить знак. Попробуйте ещё раз.")
        return
    await _show_daily_horoscope(callback.message, state, preference)


async def _show_daily_settings(
    message: Message,
    state: FSMContext,
    preference: DailyHoroscopePreferenceView,
    *,
    needs_consent: bool,
    confirmation: str = "",
) -> None:
    scheduled = daily_horoscope_enabled(preference.mode) and preference.next_delivery_at is not None
    pending = scheduled and needs_consent
    summary = render_daily_settings(preference, consent_required=pending)
    await show_screen(
        message,
        Scene.DAILY_SETTINGS,
        f"{confirmation}\n\n{summary}" if confirmation else summary,
        reply_markup=daily_settings_keyboard(
            preference.mode if scheduled else DailyHoroscopeMode.DISABLED,
            consent_required=pending,
        ),
        state=state,
    )


@router.callback_query(F.data == "daily:terms")
async def daily_delivery_terms(
    callback: CallbackQuery,
    state: FSMContext,
    privacy_retention_days: int,
) -> None:
    await callback.answer()
    if isinstance(callback.message, Message):
        await request_consent(callback.message, state, privacy_retention_days)


@router.callback_query(F.data == "daily:settings")
async def daily_horoscope_settings(
    callback: CallbackQuery,
    state: FSMContext,
    onboarding: OnboardingService,
    daily_horoscopes: DailyHoroscopePreferenceService,
) -> None:
    await callback.answer()
    if not isinstance(callback.message, Message):
        return
    await _leave_timezone_input(state)
    user = await onboarding.current_user(callback.from_user.id)
    if user is None:
        await callback.message.answer("Сначала отправьте /start.")
        return
    await _show_daily_settings(
        callback.message,
        state,
        await daily_horoscopes.current(user.id),
        needs_consent=OnboardingService.step_for(user) is OnboardingStep.CONSENT,
    )


@router.callback_query(F.data.startswith("daily:set:"))
async def set_daily_horoscope(
    callback: CallbackQuery,
    state: FSMContext,
    onboarding: OnboardingService,
    daily_horoscopes: DailyHoroscopePreferenceService,
) -> None:
    await callback.answer()
    if not isinstance(callback.message, Message):
        return
    user = await onboarding.current_user(callback.from_user.id)
    if user is None:
        await callback.message.answer("Сначала отправьте /start.")
        return
    try:
        requested_mode = DailyHoroscopeMode((callback.data or "").removeprefix("daily:set:"))
        mode = (
            DailyHoroscopeMode.MORNING
            if daily_horoscope_enabled(requested_mode)
            else DailyHoroscopeMode.DISABLED
        )
        preference = await daily_horoscopes.configure(user.id, mode)
    except (LookupError, ValueError):
        await callback.message.answer("Не удалось сохранить настройку. Попробуйте ещё раз.")
        return
    needs_consent = OnboardingService.step_for(user) is OnboardingStep.CONSENT
    await _show_daily_settings(
        callback.message,
        state,
        preference,
        needs_consent=needs_consent,
        confirmation=(
            "Настройка сохранена."
            if mode is DailyHoroscopeMode.MORNING and needs_consent
            else MODE_CONFIRMATIONS[mode]
        ),
    )


@router.callback_query(F.data == "daily:timezone")
async def request_daily_horoscope_timezone(
    callback: CallbackQuery,
    state: FSMContext,
    onboarding: OnboardingService,
) -> None:
    await callback.answer()
    if not isinstance(callback.message, Message):
        return
    if await onboarding.current_user(callback.from_user.id) is None:
        await callback.message.answer("Сначала отправьте /start.")
        return
    await state.set_state(DailyHoroscopeStates.waiting_for_timezone_difference)
    await show_screen(
        callback.message,
        Scene.DAILY_SETTINGS,
        TIMEZONE_PROMPT,
        reply_markup=daily_timezone_keyboard(),
        state=state,
    )


@router.message(DailyHoroscopeStates.waiting_for_timezone_difference)
async def set_daily_horoscope_timezone(
    message: Message,
    state: FSMContext,
    onboarding: OnboardingService,
    daily_horoscopes: DailyHoroscopePreferenceService,
) -> None:
    if message.from_user is None:
        return
    user = await onboarding.current_user(message.from_user.id)
    if user is None:
        await _leave_timezone_input(state)
        await message.answer("Сначала отправьте /start.")
        return
    try:
        difference = parse_moscow_time_difference(message.text or "")
        preference = await daily_horoscopes.set_moscow_time_difference(user.id, difference)
    except (LookupError, ValueError):
        await show_screen(
            message,
            Scene.DAILY_SETTINGS,
            TIMEZONE_ERROR,
            reply_markup=daily_timezone_keyboard(),
            state=state,
        )
        return
    await _leave_timezone_input(state)
    await _show_daily_settings(
        message,
        state,
        preference,
        needs_consent=OnboardingService.step_for(user) is OnboardingStep.CONSENT,
        confirmation=render_timezone_saved(preference),
    )


@router.callback_query(F.data.in_({"report:menu", "menu:home"}))
async def return_to_menu(callback: CallbackQuery, state: FSMContext) -> None:
    """Keep historical generic menu callbacks harmless during the migration."""

    await callback.answer()
    await state.clear()
    if isinstance(callback.message, Message):
        await show_home(callback.message, state)


@router.callback_query(F.data == "menu:privacy")
@router.callback_query(F.data.startswith("privacy:details:"))
async def privacy_screen(
    callback: CallbackQuery, state: FSMContext, privacy_retention_days: int
) -> None:
    await callback.answer()
    if isinstance(callback.message, Message):
        destination = _consent_destination(callback.data, "privacy:details:")
        await show_screen(
            callback.message,
            Scene.PRIVACY,
            texts.PRIVACY_INFO.format(days=privacy_retention_days),
            reply_markup=privacy_keyboard(destination),
            state=state,
        )


@router.callback_query(F.data.startswith("privacy:back:"))
async def privacy_back_to_consent(
    callback: CallbackQuery,
    state: FSMContext,
    privacy_retention_days: int,
) -> None:
    await callback.answer()
    if not isinstance(callback.message, Message):
        return
    destination = _consent_destination(callback.data, "privacy:back:")
    if destination is None:
        await show_screen(
            callback.message,
            Scene.MAIN_MENU,
            texts.MAIN_MENU,
            reply_markup=main_menu_keyboard(),
            state=state,
        )
        return
    await request_consent(
        callback.message,
        state,
        privacy_retention_days,
        destination=destination,
    )


@router.callback_query(F.data == "privacy:delete_all")
async def delete_all_prompt(
    callback: CallbackQuery, state: FSMContext, onboarding: OnboardingService
) -> None:
    if not private_owner(callback):
        await callback.answer(STALE, show_alert=True)
        return
    user = await onboarding.current_user(callback.from_user.id)
    if user is None or user.privacy_status != "active":
        await callback.answer(STALE, show_alert=True)
        return
    action = await prepare_confirmation(state, user.id)
    await callback.answer()
    if isinstance(callback.message, Message):
        await show_screen(
            callback.message,
            Scene.DELETE_ACCOUNT,
            texts.DELETE_ALL_PROMPT,
            reply_markup=privacy_confirmation_keyboard(action),
            state=state,
        )


@router.message(DeletionStates.confirming, F.text | F.caption)
async def delete_all_text(message: Message, state: FSMContext) -> None:
    if (
        not message.from_user
        or message.chat.type != "private"
        or message.chat.id != message.from_user.id
    ):
        return
    await state.clear()
    await show_home(message, state, text="Удаление отменено. Текст сообщения не использован.")


@router.callback_query(F.data.in_({"privacy:cancel", "privacy:menu"}))
async def delete_all_cancel(callback: CallbackQuery, state: FSMContext) -> None:
    await callback.answer()
    if isinstance(callback.message, Message):
        await discard_confirmation(state)
        cancelled = callback.data == "privacy:cancel"
        if not cancelled and await state.get_state() is None:
            await show_home(callback.message, state)
            return
        await show_screen(
            callback.message,
            Scene.DELETE_CANCELLED if cancelled else Scene.MAIN_MENU,
            texts.DELETE_ALL_CANCELLED if cancelled else texts.MAIN_MENU,
            reply_markup=main_menu_keyboard(),
            state=state,
        )


@router.callback_query(F.data.startswith(CONFIRM))
async def delete_all_confirm(
    callback: CallbackQuery,
    state: FSMContext,
    onboarding: OnboardingService,
    data_deletion: DataDeletionService,
) -> None:
    if not private_owner(callback):
        await callback.answer(STALE, show_alert=True)
        return
    user = await onboarding.current_user(callback.from_user.id)
    if (
        user is None
        or user.privacy_status != "active"
        or not await consume_confirmation(state, callback.data, user.id)
    ):
        await callback.answer(STALE, show_alert=True)
        return
    outcome = await data_deletion.delete_account(user.id)
    if outcome is not DataDeletionOutcome.DELETED:
        await callback.answer(STALE, show_alert=True)
        return
    await state.clear()
    await callback.answer()
    if isinstance(callback.message, Message):
        await send_artifact(
            callback.message, Scene.ACCOUNT_DELETED, texts.DELETE_ALL_DONE, state=state
        )


@router.callback_query(F.data.in_({"menu:balance", "credits:refresh"}))
async def balance_screen(
    callback: CallbackQuery,
    state: FSMContext,
    onboarding: OnboardingService,
    credits: CreditsService,
    billing_catalog: BillingCatalog,
    billing_settings: Settings,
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
        identity=_identity(callback),
    ):
        return
    user = await onboarding.current_user(callback.from_user.id)
    if user is None:
        return
    await close_receipt_form(state)
    balance = await credits.balance(user.id, exclude_reserved=True)
    await show_screen(
        callback.message,
        Scene.BALANCE,
        f"Доступно полных разборов: "
        f"{balance // billing_settings.reading_full_price_credits}.\n\n"
        "Выберите вариант:",
        reply_markup=products_keyboard(
            billing_catalog,
            billing_settings,
            choose_reading=True,
        ),
        state=state,
    )


def _callback_parts(callback: CallbackQuery) -> list[str]:
    return (callback.data or "").split(":")


@router.callback_query(F.data.startswith("credits:buy:"))
async def buy_credits(
    callback: CallbackQuery,
    state: FSMContext,
    onboarding: OnboardingService,
    payments: PaymentService | None,
    billing_catalog: BillingCatalog,
    billing_settings: Settings,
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
        identity=_identity(callback),
    ):
        return
    user = await onboarding.current_user(callback.from_user.id)
    if user is None:
        return
    product_code, _, back_token = (callback.data or "").removeprefix("credits:buy:").partition(":")
    token = await select_checkout_reading(callback.message, state, product_code, back_token)
    if payments is None or billing_settings.billing_enabled:
        market = payment_market_keyboard(
            product_code,
            catalog=billing_catalog,
            settings=billing_settings,
            token=token,
        )
        if not has_payment_routes(market):
            await show_screen(
                callback.message,
                Scene.CHECKOUT_UNAVAILABLE,
                texts.PURCHASES_PAUSED,
                reply_markup=market,
                state=state,
            )
            return
        await show_screen(
            callback.message,
            Scene.PAYMENT_MARKET,
            "Выберите способ оплаты.",
            reply_markup=market,
            state=state,
        )
        return
    outcome = await payments.create_checkout(user.id, product_code)
    if outcome.outcome is CheckoutOutcome.CREATING:
        await show_screen(
            callback.message,
            Scene.CHECKOUT,
            texts.CHECKOUT_CREATING,
            reply_markup=checkout_creating_keyboard(product_code, token),
            state=state,
        )
        return
    if (
        outcome.outcome not in {CheckoutOutcome.CREATED, CheckoutOutcome.EXISTING}
        or outcome.checkout is None
    ):
        await show_screen(
            callback.message,
            Scene.CHECKOUT_UNAVAILABLE,
            texts.CHECKOUT_UNAVAILABLE,
            reply_markup=payment_market_keyboard(
                product_code,
                catalog=billing_catalog,
                settings=billing_settings,
                token=token,
            ),
            state=state,
        )
        return
    await show_screen(
        callback.message,
        Scene.CHECKOUT,
        "Тестовая оплата — реальные деньги не списываются.",
        reply_markup=checkout_keyboard(outcome.checkout.url, product_code, token),
        state=state,
    )


@router.callback_query(F.data.startswith("credits:offer:"))
async def create_production_checkout(
    callback: CallbackQuery,
    state: FSMContext,
    onboarding: OnboardingService,
    checkout: CheckoutService,
    billing_settings: Settings,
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
        identity=_identity(callback),
    ):
        return
    user = await onboarding.current_user(callback.from_user.id)
    if user is None:
        return
    await close_receipt_form(state)
    state_data = await state.get_data()
    parts = _callback_parts(callback)
    if len(parts) not in (5, 6):
        await show_screen(
            callback.message,
            Scene.CHECKOUT_UNAVAILABLE,
            texts.CHECKOUT_STALE_BUTTON,
            reply_markup=back_to_balance_keyboard(),
            state=state,
        )
        return
    _, _, product_code, market, currency = parts[:5]
    token = checkout_token(state_data, product_code, parts[5] if len(parts) == 6 else None)
    reading_target = parse_reading_resume_callback(_stored_resume(state_data)) if token else None
    if billing_settings.yookassa_receipts_required and market == "RU" and currency == "RUB":
        await state.set_state(PaymentStates.waiting_for_receipt_contact)
        state_data.update(product_code=product_code, market=market, currency=currency)
        if token:
            state_data["receipt_token"] = token
        else:
            state_data.pop("receipt_token", None)
        await state.set_data(state_data)
        await show_screen(
            callback.message,
            Scene.RECEIPT_CONTACT,
            texts.RECEIPT_CONTACT,
            reply_markup=receipt_contact_keyboard(product_code, token),
            state=state,
        )
        return
    try:
        result = await checkout.create_one_time_checkout(
            user.id,
            product_code,
            market,
            currency,
            reading_target=reading_target,
        )
    except CheckoutRejectedError:
        await show_screen(
            callback.message,
            Scene.CHECKOUT_UNAVAILABLE,
            texts.CHECKOUT_UNAVAILABLE,
            reply_markup=checkout_unavailable_keyboard(product_code, market, currency, token),
            state=state,
        )
        return
    if not result.url:
        await show_screen(
            callback.message,
            Scene.CHECKOUT,
            texts.CHECKOUT_CREATING,
            reply_markup=checkout_creating_keyboard(product_code, token),
            state=state,
        )
        return
    await show_screen(
        callback.message,
        Scene.CHECKOUT,
        "Откройте защищённую страницу платёжного провайдера.",
        reply_markup=checkout_keyboard(result.url, product_code, token),
        state=state,
    )


@router.message(PaymentStates.waiting_for_receipt_contact)
async def receive_receipt_contact(
    message: Message,
    state: FSMContext,
    onboarding: OnboardingService,
    checkout: CheckoutService,
    privacy_retention_days: int,
    billing_settings: Settings | None = None,
) -> None:
    data = await state.get_data()
    if message.from_user is not None and not await onboarding.analysis_allowed(
        message.from_user.id
    ):
        # A durable FSM can outlive the screen that opened it; a receipt contact is
        # personal data and must not be accepted on an unaccepted-terms account.
        await request_consent(message, state, privacy_retention_days)
        return
    if message.from_user is None or not message.text:
        await _clear_payment_state(state, data)
        await show_screen(
            message,
            Scene.CHECKOUT_UNAVAILABLE,
            "Контакт для чека не получен. Оплата отменена.",
            state=state,
        )
        return
    token = checkout_token(data, str(data.get("product_code")), data.get("receipt_token"))
    try:
        contact = validate_receipt_contact(message.text)
        product_code = str(data["product_code"])
        market = str(data["market"])
        currency = str(data["currency"])
        user = await onboarding.current_user(message.from_user.id)
        if user is None:
            raise CheckoutRejectedError("user not found")
        result = await checkout.create_one_time_checkout(
            user.id,
            product_code,
            market,
            currency,
            receipt_contact=contact.value,
            reading_target=parse_reading_resume_callback(_stored_resume(data)) if token else None,
        )
    except InvalidReceiptContactError:
        await show_screen(
            message,
            Scene.RECEIPT_CONTACT,
            "Некорректный email или телефон. Проверьте формат и отправьте ещё раз.",
            reply_markup=receipt_contact_keyboard(
                str(data.get("product_code", "reading_single")), token
            ),
            state=state,
        )
        return
    except (CheckoutRejectedError, KeyError):
        await _clear_payment_state(state, data)
        await show_screen(
            message,
            Scene.CHECKOUT_UNAVAILABLE,
            texts.CHECKOUT_UNAVAILABLE,
            reply_markup=(
                checkout_unavailable_keyboard(
                    str(data.get("product_code", "reading_single")),
                    str(data.get("market", "RU")),
                    str(data.get("currency", "RUB")),
                    token,
                )
            ),
            state=state,
        )
        return
    await _clear_payment_state(state, data)
    if result.url:
        await show_screen(
            message,
            Scene.CHECKOUT,
            "Откройте защищённую страницу платёжного провайдера.",
            reply_markup=checkout_keyboard(result.url, product_code, token),
            state=state,
        )
    else:
        await show_screen(
            message,
            Scene.CHECKOUT,
            texts.CHECKOUT_CREATING,
            reply_markup=checkout_creating_keyboard(product_code, token),
            state=state,
        )


@router.callback_query(F.data == "credits:receipt:cancel")
async def cancel_receipt_contact(callback: CallbackQuery, state: FSMContext) -> None:
    await state.clear()
    await callback.answer()
    if isinstance(callback.message, Message):
        await show_screen(
            callback.message,
            Scene.MAIN_MENU,
            "Оплата отменена.",
            reply_markup=main_menu_keyboard(),
            state=state,
        )
