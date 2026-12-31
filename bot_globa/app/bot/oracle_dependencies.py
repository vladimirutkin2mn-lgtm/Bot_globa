"""Per-update dependencies for the AI-oracle Telegram runtime."""

import logging
from collections.abc import Awaitable, Callable
from typing import Any

from aiogram import BaseMiddleware
from aiogram.filters import CommandObject
from aiogram.types import CallbackQuery, Message, TelegramObject, Update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.bot.numa_runtime_analytics import (
    runtime_attribution_for_user,
    runtime_entity_id,
    runtime_signal,
)
from app.config import Settings
from app.domain.billing import BillingCatalog
from app.domain.products import ProductCatalog
from app.providers.analytics import AnalyticsClient
from app.providers.llm.base import LLMClient
from app.providers.numa_product_analytics import ProductFunnelEvent
from app.providers.payments.base import PaymentProvider
from app.providers.payments.gateway import OneTimePaymentGateway
from app.repositories.users import SqlAlchemyUserRepository
from app.services.checkout_service import CheckoutService
from app.services.credits_service import CreditsService
from app.services.daily_horoscope import DailyHoroscopePreferenceService
from app.services.daily_horoscope_snapshot import (
    DailyHoroscopeSnapshotService,
    DailyShareThemeReader,
)
from app.services.data_deletion import DataDeletionService
from app.services.numa_delivery_analytics import NumaDeliveryAnalytics
from app.services.numa_product_analytics import NumaProductAnalytics
from app.services.numa_reading_funnel import (
    NumaReadingFunnelAnalytics,
    SqlAlchemyNumaReadingFunnelStore,
)
from app.services.numa_reading_funnel_signal import clear_reading_funnel_signal
from app.services.onboarding import OnboardingService
from app.services.oracle_memory_quality_service import QualityManagedOracleMemoryService
from app.services.payment_completion_service import PaymentCompletionService
from app.services.payment_service import PaymentService
from app.services.payment_status_service import PaymentStatusService
from app.services.preview_entitlement import PreviewEntitlementService
from app.services.reading_story import ReadingStoryService
from app.services.refund_service import RefundService
from app.services.sensitive_content import AESGCMSensitiveContentCipher, decode_configured_key
from app.services.subscription_checkout_service import SubscriptionCheckoutService
from app.services.subscription_management_service import SubscriptionManagementService
from app.services.telegram_stars_service import TelegramStarsPaymentService

logger = logging.getLogger(__name__)


class OracleDependencyMiddleware(BaseMiddleware):
    """Inject only shared platform/oracle dependencies into active Telegram routes."""

    def __init__(
        self,
        sessions: async_sessionmaker[AsyncSession],
        analytics: AnalyticsClient,
        settings: Settings,
        payment_provider: PaymentProvider | None,
        product_catalog: ProductCatalog,
        checkout_service: CheckoutService,
        subscription_checkout: SubscriptionCheckoutService | None = None,
        subscriptions: SubscriptionManagementService | None = None,
        refunds: RefundService | None = None,
        telegram_stars: TelegramStarsPaymentService | None = None,
        payment_gateways: dict[str, OneTimePaymentGateway] | None = None,
        payment_completion: PaymentCompletionService | None = None,
        llm: LLMClient | None = None,
    ) -> None:
        self._sessions = sessions
        self._daily_share_themes = DailyShareThemeReader(sessions)
        self._analytics = analytics
        self._numa_product_analytics = NumaProductAnalytics(analytics)
        store = SqlAlchemyNumaReadingFunnelStore(sessions)
        self._numa_delivery_analytics = NumaDeliveryAnalytics(store, self._numa_product_analytics)
        self._numa_reading_funnel = NumaReadingFunnelAnalytics(store, self._numa_product_analytics)
        self._settings = settings
        self._payment_provider = payment_provider
        self._product_catalog = product_catalog
        # Built once: every price shown in Telegram resolves through this catalog, and
        # rebuilding it per keyboard would repeat the whole product/market expansion.
        self._billing_catalog = BillingCatalog(settings)
        self._checkout_service = checkout_service
        self._subscription_checkout = subscription_checkout
        self._subscriptions = subscriptions
        self._refunds = refunds
        self._telegram_stars = telegram_stars
        self._payment_gateways = payment_gateways or {}
        self._payment_completion = payment_completion
        self._llm = llm

    async def __call__(
        self,
        handler: Callable[[TelegramObject, dict[str, Any]], Awaitable[Any]],
        event: TelegramObject,
        data: dict[str, Any],
    ) -> Any:
        clear_reading_funnel_signal()
        async with self._sessions() as session:
            cipher = AESGCMSensitiveContentCipher(
                decode_configured_key(self._settings.content_encryption_key.get_secret_value())
            )
            daily_horoscopes = DailyHoroscopePreferenceService(self._sessions)
            daily_snapshots = DailyHoroscopeSnapshotService(self._sessions, self._llm)
            onboarding = OnboardingService(
                SqlAlchemyUserRepository(session), self._analytics, daily_horoscopes
            )
            data["onboarding"] = onboarding
            data["oracle_memory"] = QualityManagedOracleMemoryService(self._sessions, cipher)
            data["reading_stories"] = ReadingStoryService(self._sessions, cipher)
            data["credits"] = CreditsService(self._sessions)
            data["previews"] = PreviewEntitlementService(self._sessions)
            data["catalog"] = self._product_catalog
            data["billing_catalog"] = self._billing_catalog
            data["payments"] = (
                PaymentService(
                    self._sessions,
                    self._product_catalog,
                    self._payment_provider,
                    self._analytics,
                    self._settings.payment_provider,
                    self._settings.checkout_creation_lease_seconds,
                )
                if self._payment_provider is not None
                else None
            )
            data["checkout"] = self._checkout_service
            data["payment_status"] = PaymentStatusService(
                self._sessions,
                self._settings.billing_pending_reconciliation_seconds,
                self._payment_gateways,
                self._payment_completion,
            )
            data["subscription_checkout"] = self._subscription_checkout
            data["subscriptions"] = self._subscriptions
            data["refunds"] = self._refunds
            data["telegram_stars"] = self._telegram_stars
            data["billing_settings"] = self._settings
            # Transitional handler coordinate only: value now comes from the Oracle price.
            data["analysis_price"] = self._settings.reading_full_price_credits
            data["analytics"] = self._analytics
            data["numa_product_analytics"] = self._numa_product_analytics
            data["data_deletion"] = DataDeletionService(
                session, self._analytics, renewal_cipher=cipher
            )
            data["daily_horoscopes"] = daily_horoscopes
            data["daily_snapshots"] = daily_snapshots
            data["daily_share_themes"] = self._daily_share_themes
            data["privacy_retention_days"] = self._settings.raw_content_retention_days
            try:
                result = await handler(event, data)
            except Exception:
                await self._track_reading_funnel(handler_succeeded=False)
                raise
            finally:
                # A cleanup error after the final Telegram ACK cannot undo delivery.
                await self._track_confirmed_delivery()
            await self._track_reading_funnel(handler_succeeded=True)
            return result

    async def track_entry(
        self,
        handler: Callable[[TelegramObject, dict[str, Any]], Awaitable[Any]],
        event: TelegramObject,
        data: dict[str, Any],
    ) -> Any:
        result = await handler(event, data)
        if isinstance(event, CallbackQuery) and not isinstance(event.message, Message):
            return result
        update = data.get("event_update")
        if not isinstance(update, Update):
            return result
        try:
            command = data.get("command")
            signal = runtime_signal(
                update, command=command if isinstance(command, CommandObject) else None
            )
            if signal is None:
                return result
            internal_user_id = None
            if signal.telegram_user_id is not None:
                onboarding: OnboardingService = data["onboarding"]
                user = await onboarding.current_user(signal.telegram_user_id)
                if user is not None:
                    internal_user_id = user.id
            attribution = runtime_attribution_for_user(signal, internal_user_id)
            await self._numa_product_analytics.track(
                user_id=internal_user_id,
                entity_id=runtime_entity_id(signal, internal_user_id),
                event=ProductFunnelEvent.ENTRY,
                attribution=attribution,
            )
        except Exception:
            logger.warning("numa_runtime_analytics_failed")
        return result

    async def _track_confirmed_delivery(self) -> None:
        try:
            await self._numa_delivery_analytics.confirm_current_free_answer()
        except Exception:
            # A delivered Telegram answer stays successful even if analytics is unavailable.
            logger.warning("numa_delivery_analytics_failed")

    async def _track_reading_funnel(self, *, handler_succeeded: bool) -> None:
        try:
            await self._numa_reading_funnel.confirm_current_outcome(
                handler_succeeded=handler_succeeded
            )
        except Exception:
            # Payment and entitlement state are authoritative; analytics is best-effort only.
            logger.warning("numa_reading_funnel_analytics_failed")
