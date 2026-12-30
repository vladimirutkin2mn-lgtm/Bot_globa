"""Payment recovery UX: make “Обновить доступ” actually verify pending payments."""

from aiogram import F
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, Message

from app.bot import core_handlers, subscription_handlers, texts
from app.bot.consent import ensure_consent
from app.bot.keyboards import products_keyboard
from app.bot.scene_media import Scene
from app.bot.screen import show_screen
from app.config import Settings
from app.domain.billing import BillingCatalog
from app.providers.payments.telegram_stars import TELEGRAM_STARS_PROVIDER
from app.services.credits_service import CreditsService
from app.services.onboarding import OnboardingService
from app.services.payment_status_service import PaymentStatusService, PaymentStatusView
from app.services.subscription_management_service import SubscriptionManagementService

_INSTALL_MARKERS: set[str] = set()
_PAYMENT_BALANCE_CALLBACKS = frozenset({"menu:balance", "credits:refresh"})
_SUBSCRIPTION_STATUS_CALLBACK = "subscription:refresh"


def _status_copy(view: PaymentStatusView | None) -> str:
    if view is None:
        return ""
    if view.status == "completed":
        return "\n\n✅ Последняя оплата зачислена."
    if view.status in {"creating", "pending"}:
        icon = "🔄" if view.reconciliation_requested else "⏳"
        return f"\n\n{icon} Проверяем последнюю оплату. Это может занять несколько секунд."
    if view.status == "manual_review":
        suffix = f" Код: {view.failure_code}." if view.failure_code else ""
        return "\n\n⚠️ Последняя оплата требует ручной проверки." + suffix
    if view.status in {"failed", "cancelled"}:
        return "\n\n❌ Последняя попытка оплаты не была подтверждена провайдером."
    return f"\n\nСтатус последней оплаты: {view.status}."


async def balance_with_payment_status(
    callback: CallbackQuery,
    state: FSMContext,
    onboarding: OnboardingService,
    credits: CreditsService,
    billing_catalog: BillingCatalog,
    billing_settings: Settings,
    payment_status: PaymentStatusService,
    privacy_retention_days: int,
    subscriptions: SubscriptionManagementService | None = None,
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
        identity=core_handlers._identity(callback),
    ):
        return
    user = await onboarding.current_user(callback.from_user.id)
    if user is None:
        return
    await core_handlers.close_receipt_form(state)
    payment = (
        await payment_status.refresh(user.id)
        if callback.data == "credits:refresh"
        else await payment_status.latest(user.id)
    )
    balance = await credits.balance(user.id, exclude_reserved=True)
    current = await subscriptions.current(user.id) if subscriptions is not None else None
    resume = None
    if (
        balance >= billing_settings.reading_full_price_credits
        and payment is not None
        and payment.status == "completed"
        and payment.provider == TELEGRAM_STARS_PROVIDER
    ):
        resume = core_handlers.confirmed_stars_resume(await state.get_data(), payment.order_id)
    await show_screen(
        callback.message,
        Scene.BALANCE,
        (
            "Доступно глубоких разборов: "
            f"{balance // billing_settings.reading_full_price_credits}."
            f"{_status_copy(payment)}"
            f"{texts.session_terms_for(resume)}\n\nВыберите вариант:"
        ),
        reply_markup=products_keyboard(
            billing_catalog,
            billing_settings,
            resume_callback=resume,
            choose_reading=True,
            has_subscription=current is not None,
        ),
        state=state,
    )


def install_payment_status_handlers() -> None:
    """Give generic balance callbacks to payment recovery, not the subscription router.

    ``subscription_router`` is included before ``core_router`` in the dispatcher. Its
    historical balance handler therefore shadowed the provider-backed refresh installed
    by PR #135 even though both handlers existed. Remove that broad registration, keep the
    same subscription handler only for its own refresh callback, and let the generic
    balance callbacks fall through to the canonical payment-status handler.
    """

    if "payment_status" in _INSTALL_MARKERS:
        return

    subscription_router = subscription_handlers.router
    subscription_router.callback_query.handlers[:] = [
        handler
        for handler in subscription_router.callback_query.handlers
        if handler.callback is not subscription_handlers.balance_and_subscription_screen
    ]
    subscription_router.callback_query(F.data == _SUBSCRIPTION_STATUS_CALLBACK)(
        subscription_handlers.balance_and_subscription_screen
    )

    core_router = core_handlers.router
    core_router.callback_query.handlers[:] = [
        handler
        for handler in core_router.callback_query.handlers
        if handler.callback is not core_handlers.balance_screen
    ]
    core_router.callback_query(F.data.in_(_PAYMENT_BALANCE_CALLBACKS))(balance_with_payment_status)
    _INSTALL_MARKERS.add("payment_status")
