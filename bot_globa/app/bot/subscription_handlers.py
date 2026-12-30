"""Telegram subscription checkout and lifecycle management."""

from uuid import UUID

from aiogram import F, Router
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from app.bot import texts
from app.bot.consent import ensure_consent
from app.bot.core_handlers import close_receipt_form, select_checkout_reading
from app.bot.keyboards import (
    back_to_balance_keyboard,
    has_payment_routes,
    payment_market_keyboard,
    payment_methods_back_button,
    products_keyboard,
)
from app.bot.pricing import subscription_offer_terms
from app.bot.scene_media import Scene
from app.bot.screen import show_screen
from app.config import Settings
from app.db.models import User
from app.domain.billing import BillingCatalog
from app.services.credits_service import CreditsService
from app.services.onboarding import OnboardingService
from app.services.subscription_checkout_service import (
    SubscriptionCheckoutRejectedError,
    SubscriptionCheckoutService,
)
from app.services.subscription_management_service import (
    SubscriptionManagementOutcome,
    SubscriptionManagementService,
    SubscriptionView,
)

router = Router(name="subscriptions")


def subscription_market_keyboard(
    catalog: BillingCatalog,
    settings: Settings,
    token: str | None = None,
) -> InlineKeyboardMarkup:
    return payment_market_keyboard(
        "subscription_monthly",
        catalog=catalog,
        settings=settings,
        recurring=True,
        token=token,
    )


def subscription_checkout_keyboard(url: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="Открыть защищённую оплату", url=url)],
            [InlineKeyboardButton(text="Обновить статус", callback_data="subscription:refresh")],
            [payment_methods_back_button("subscription_monthly")],
        ]
    )


def subscription_methods_back_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[[payment_methods_back_button("subscription_monthly")]]
    )


def subscription_management_keyboard(
    value: SubscriptionView, *, can_resume: bool = True
) -> InlineKeyboardMarkup:
    action = (
        InlineKeyboardButton(
            text="Возобновить автопродление",
            callback_data=f"subscription:resume:{value.id}",
        )
        if value.status == "cancel_at_period_end"
        else InlineKeyboardButton(
            text="Отключить автопродление",
            callback_data=f"subscription:cancel:{value.id}",
        )
    )
    return InlineKeyboardMarkup(
        inline_keyboard=[
            *([[action]] if can_resume or value.status != "cancel_at_period_end" else []),
            [InlineKeyboardButton(text="Обновить статус", callback_data="subscription:refresh")],
            [InlineKeyboardButton(text="← Назад в меню", callback_data="report:menu")],
        ]
    )


def _status_text(value: SubscriptionView) -> str:
    labels = {
        "incomplete": "ожидает первой оплаты",
        "active": "активна",
        "past_due": "платёж не прошёл",
        "cancel_at_period_end": "автопродление отключено",
        "paused": "приостановлена",
    }
    boundary = (
        value.current_period_end.strftime("%d.%m.%Y")
        if value.current_period_end is not None
        else "не определена"
    )
    suffix = (
        f"Доступ сохранится до {boundary}."
        if value.status == "cancel_at_period_end"
        else f"Следующая граница периода: {boundary}."
    )
    return f"Подписка: {labels.get(value.status, value.status)}.\n{suffix}"


def _subscription_scene(value: SubscriptionView) -> Scene:
    if value.status == "cancel_at_period_end":
        return Scene.SUBSCRIPTION_CANCEL
    if value.status == "past_due":
        return Scene.SUBSCRIPTION_PAST_DUE
    if value.status == "active":
        return Scene.SUBSCRIPTION_ACTIVE
    return Scene.SUBSCRIPTION_CHECKOUT


def subscription_choice_text(catalog: BillingCatalog, settings: Settings) -> str:
    """Show the exact current subscription terms before a buyer picks a payment rail."""

    return (
        f"Numa Plus: {subscription_offer_terms(catalog, settings)}.\n"
        "Выберите способ оплаты. Провайдер покажет сумму и подтвердит условия до оплаты."
    )


async def _current_user_subscription(
    callback: CallbackQuery,
    onboarding: OnboardingService,
    subscriptions: SubscriptionManagementService | None,
) -> tuple[User | None, SubscriptionView | None]:
    user = await onboarding.current_user(callback.from_user.id)
    current = (
        None if user is None or subscriptions is None else await subscriptions.current(user.id)
    )
    return user, current


@router.callback_query(F.data.in_({"menu:balance", "credits:refresh", "subscription:refresh"}))
async def balance_and_subscription_screen(
    callback: CallbackQuery,
    state: FSMContext,
    onboarding: OnboardingService,
    credits: CreditsService,
    billing_catalog: BillingCatalog,
    subscriptions: SubscriptionManagementService | None,
    billing_settings: Settings,
    analysis_price: int,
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
    ):
        return
    user, current = await _current_user_subscription(callback, onboarding, subscriptions)
    if user is None:
        return
    await close_receipt_form(state)
    balance = await credits.balance(user.id, exclude_reserved=True)
    subscription_note = (
        "\n\n" + _status_text(current)
        if current is not None
        else (
            f"\n\nNuma Plus: {subscription_offer_terms(billing_catalog, billing_settings)}."
            if billing_settings.subscriptions_enabled
            else ""
        )
    )
    await show_screen(
        callback.message,
        _subscription_scene(current) if current is not None else Scene.BALANCE,
        f"Доступно сеансов: {balance // analysis_price}.{subscription_note}",
        reply_markup=(
            subscription_management_keyboard(
                current, can_resume=subscriptions is not None and subscriptions.can_resume
            )
            if current is not None
            else products_keyboard(billing_catalog, billing_settings)
        ),
        state=state,
    )


@router.callback_query(F.data.startswith("credits:buy:subscription_monthly:"))
@router.callback_query(F.data == "credits:buy:subscription_monthly")
async def choose_subscription_market(
    callback: CallbackQuery,
    state: FSMContext,
    onboarding: OnboardingService,
    subscriptions: SubscriptionManagementService | None,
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
    ):
        return
    user, current = await _current_user_subscription(callback, onboarding, subscriptions)
    if user is None:
        return
    if current is not None:
        await close_receipt_form(state)
        await show_screen(
            callback.message,
            _subscription_scene(current),
            _status_text(current),
            reply_markup=subscription_management_keyboard(
                current, can_resume=subscriptions is not None and subscriptions.can_resume
            ),
            state=state,
        )
        return
    back_token = (callback.data or "").removeprefix("credits:buy:").partition(":")[2]
    token = await select_checkout_reading(
        callback.message, state, "subscription_monthly", back_token
    )
    keyboard = subscription_market_keyboard(billing_catalog, billing_settings, token)
    if not billing_settings.subscriptions_enabled or not has_payment_routes(keyboard):
        # Distinguish "only the recurring rail is off" from "the shop is off": offering the
        # other products is a way forward in the first case and a dead end in the second.
        shop_open = billing_settings.permits_new_checkout()
        await show_screen(
            callback.message,
            Scene.CHECKOUT_UNAVAILABLE,
            texts.SUBSCRIPTION_PAUSED if shop_open else texts.PURCHASES_PAUSED,
            reply_markup=(
                products_keyboard(billing_catalog, billing_settings)
                if shop_open
                else back_to_balance_keyboard()
            ),
            state=state,
        )
        return
    await show_screen(
        callback.message,
        Scene.SUBSCRIPTION_CHOICE,
        subscription_choice_text(billing_catalog, billing_settings),
        reply_markup=keyboard,
        state=state,
    )


@router.callback_query(F.data.startswith("credits:offer:subscription_monthly:"))
async def create_subscription_checkout(
    callback: CallbackQuery,
    state: FSMContext,
    onboarding: OnboardingService,
    subscription_checkout: SubscriptionCheckoutService | None,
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
    ):
        return
    user = await onboarding.current_user(callback.from_user.id)
    if user is None or subscription_checkout is None:
        return
    await close_receipt_form(state)
    parts = (callback.data or "").split(":")
    if len(parts) != 5:
        await show_screen(
            callback.message,
            Scene.CHECKOUT_UNAVAILABLE,
            texts.CHECKOUT_STALE_BUTTON,
            reply_markup=back_to_balance_keyboard(),
            state=state,
        )
        return
    _, _, product_code, market, currency = parts
    try:
        result = await subscription_checkout.create_checkout(
            user.id, product_code, market, currency
        )
    except SubscriptionCheckoutRejectedError:
        await show_screen(
            callback.message,
            Scene.CHECKOUT_UNAVAILABLE,
            "Подписка сейчас недоступна. Попробуйте позже.",
            reply_markup=subscription_methods_back_keyboard(),
            state=state,
        )
        return
    if result.url is None:
        await show_screen(
            callback.message,
            Scene.SUBSCRIPTION_CHECKOUT,
            "Подписка создаётся — покупка не потеряна. Обновите статус через несколько секунд.",
            reply_markup=subscription_methods_back_keyboard(),
            state=state,
        )
        return
    provider = "YooKassa" if market == "RU" else "Stripe"
    await show_screen(
        callback.message,
        Scene.SUBSCRIPTION_CHECKOUT,
        f"{provider} покажет сумму, период и условия автопродления до подтверждения оплаты.",
        reply_markup=subscription_checkout_keyboard(result.url),
        state=state,
    )


@router.callback_query(F.data.startswith("subscription:cancel:"))
async def cancel_subscription(
    callback: CallbackQuery,
    state: FSMContext,
    onboarding: OnboardingService,
    subscriptions: SubscriptionManagementService | None,
) -> None:
    await _change_subscription(callback, state, onboarding, subscriptions, resume=False)


@router.callback_query(F.data.startswith("subscription:resume:"))
async def resume_subscription(
    callback: CallbackQuery,
    state: FSMContext,
    onboarding: OnboardingService,
    subscriptions: SubscriptionManagementService | None,
) -> None:
    await _change_subscription(callback, state, onboarding, subscriptions, resume=True)


async def _change_subscription(
    callback: CallbackQuery,
    state: FSMContext,
    onboarding: OnboardingService,
    subscriptions: SubscriptionManagementService | None,
    *,
    resume: bool,
) -> None:
    user = await onboarding.current_user(callback.from_user.id)
    try:
        subscription_id = UUID((callback.data or "").split(":")[-1])
    except ValueError:
        await callback.answer("Подписка не найдена.", show_alert=True)
        return
    if user is None or subscriptions is None:
        await callback.answer("Подписка недоступна.", show_alert=True)
        return
    outcome = (
        await subscriptions.resume(user.id, subscription_id)
        if resume
        else await subscriptions.cancel(user.id, subscription_id)
    )
    await callback.answer()
    if not isinstance(callback.message, Message):
        return
    if outcome is SubscriptionManagementOutcome.UPDATED:
        current = await subscriptions.current(user.id)
        text = (
            "Автопродление возобновлено."
            if resume
            else "Автопродление отключено. Уже доступные сеансы сохраняются."
        )
        await show_screen(
            callback.message,
            Scene.SUBSCRIPTION_RESUME if resume else Scene.SUBSCRIPTION_CANCEL,
            text,
            reply_markup=(
                subscription_management_keyboard(
                    current, can_resume=subscriptions is not None and subscriptions.can_resume
                )
                if current is not None
                else back_to_balance_keyboard()
            ),
            state=state,
        )
    elif outcome is SubscriptionManagementOutcome.ALREADY_SET:
        await show_screen(
            callback.message,
            Scene.SUBSCRIPTION_RESUME if resume else Scene.SUBSCRIPTION_CANCEL,
            "Состояние подписки уже актуально.",
            reply_markup=back_to_balance_keyboard(),
            state=state,
        )
    elif outcome is SubscriptionManagementOutcome.UNAVAILABLE:
        await show_screen(
            callback.message,
            Scene.CHECKOUT_UNAVAILABLE,
            "Нет подтверждения. Проверьте автопродление там, где оформили подписку.",
            reply_markup=back_to_balance_keyboard(),
            state=state,
        )
    else:
        await show_screen(
            callback.message,
            Scene.CHECKOUT_UNAVAILABLE,
            "Подписка не найдена.",
            reply_markup=back_to_balance_keyboard(),
            state=state,
        )
