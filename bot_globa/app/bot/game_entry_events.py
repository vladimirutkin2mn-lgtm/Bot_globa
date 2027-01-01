"""Measure the destination, never the group, pair or choice of phrase."""

import logging
from uuid import UUID, uuid5

from aiogram.types import Update

from app.observability.context import reset_correlation_id, set_correlation_id
from app.providers.analytics import AnalyticsClient
from app.providers.numa_product_analytics import (
    GROUP_FUNNEL_SOURCE,
    GroupFunnelEvent,
    ProductFlow,
    ProductFunnelEvent,
    ProductSource,
)
from app.services.numa_product_analytics import NumaProductAnalytics, ProductAttribution
from app.services.onboarding import OnboardingService

logger = logging.getLogger(__name__)
_OPEN_NAMESPACE = UUID("c72c69e8-df64-4394-9ae4-8dacacc12d0f")
GAME_TARGETS = {
    "game_duel_astro": "astro",
    "game_compatibility_love": "love",
    "game_compatibility_astro": "astro",
}
WORK_ASK = "work_phrase_ask"
_SOURCES = {
    "game_duel_astro": ProductSource.GROUP_DUEL,
    "game_compatibility_love": ProductSource.GROUP_COMPATIBILITY,
    "game_compatibility_astro": ProductSource.GROUP_COMPATIBILITY,
    WORK_ASK: ProductSource.GROUP_COMPATIBILITY,
}


async def track_phrase_open(analytics: AnalyticsClient, update: Update | None) -> None:
    """Count successful /start impressions. A retry shares a key, two opens do not."""
    # The update number is unique across the bot. No chat or actor identifier is needed.
    key = uuid5(_OPEN_NAMESPACE, str(update.update_id)).hex if update is not None else None
    _, token = set_correlation_id(key)
    try:
        await analytics.track(
            None, GroupFunnelEvent.WORK_PHRASE_OPENED.value, {"source": GROUP_FUNNEL_SOURCE}
        )
    except Exception:
        logger.warning("numa_phrase_open_tracking_failed")
    finally:
        reset_correlation_id(token)


async def track_game_entry(
    onboarding: OnboardingService,
    telegram_user_id: int,
    analytics: NumaProductAnalytics,
    payload: str,
) -> None:
    """Only after the existing intake or consent screen has been delivered."""
    source = _SOURCES.get(payload)
    if source is None:
        return
    try:
        user = await onboarding.current_user(telegram_user_id)
        if user is None:
            return
        campaign = f"{payload}_v1"
        await analytics.track(
            user_id=user.id,
            entity_id=uuid5(user.id, f"share-recipient:{campaign}"),
            event=ProductFunnelEvent.RECIPIENT_ENTRY,
            attribution=ProductAttribution(
                flow=ProductFlow.GROUP, source=source, scenario_version=campaign
            ),
            properties={"campaign_code": campaign},
        )
    except Exception:
        # An outage here cannot invalidate a delivered prompt or roll back its FSM.
        logger.warning("numa_game_entry_tracking_failed")
