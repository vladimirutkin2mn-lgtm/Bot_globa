"""Anonymous transitions shared by the compatibility and duel routes."""

from hashlib import sha256
from typing import Literal

from aiogram.types import CallbackQuery, Message

from app.observability.context import reset_correlation_id, set_correlation_id
from app.providers.analytics import AnalyticsClient
from app.providers.numa_product_analytics import GROUP_FUNNEL_SOURCE, GroupFunnelEvent


async def track_game_transition(
    callback: CallbackQuery,
    message: Message,
    analytics: AnalyticsClient,
    event: GroupFunnelEvent,
    *,
    game: Literal["compatibility", "duel"],
    angle: str | None = None,
) -> None:
    """Reuse the provider's unique event key for one transition per lobby and angle."""
    transition = f"{game}:{event.value}:{callback.chat_instance}:{message.message_id}"
    if angle is not None:
        transition += f":{angle}"
    _, token = set_correlation_id(sha256(transition.encode()).hexdigest())
    try:
        await analytics.track(None, event.value, {"source": GROUP_FUNNEL_SOURCE, "game": game})
    finally:
        reset_correlation_id(token)
