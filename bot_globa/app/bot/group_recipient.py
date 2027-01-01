"""Private handoffs from group games carry a fixed game and destination only."""

from aiogram import F, Router
from aiogram.filters import CommandObject, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.types import Message, TelegramObject

from app.bot.game_entry_events import GAME_TARGETS, track_game_entry
from app.bot.horoscope_handlers import HoroscopeHandlers
from app.bot.persona_flows import LOVE_ORACLE_FLOW
from app.bot.persona_handlers import PersonaReadingHandlers
from app.services.birth_profile import BirthProfileService
from app.services.numa_product_analytics import NumaProductAnalytics
from app.services.onboarding import OnboardingService

router = Router(name="group-recipient")


def is_game_link(event: TelegramObject) -> bool:
    """Protect drafts even from malformed variants before command dispatch."""
    if not isinstance(event, Message) or event.chat.type != "private":
        return False
    parts = (event.text or event.caption or "").split(maxsplit=1)
    return (
        len(parts) == 2 and parts[0].partition("@")[0] == "/start" and parts[1].startswith("game_")
    )


@router.message(F.text, CommandStart(deep_link=True, magic=F.args.in_(GAME_TARGETS)))
async def enter(
    message: Message,
    command: CommandObject,
    state: FSMContext,
    onboarding: OnboardingService,
    birth_profile_service: BirthProfileService,
    privacy_retention_days: int,
    numa_product_analytics: NumaProductAnalytics,
) -> None:
    """Reuse the ordinary consent and profile gates, then record a successful landing."""
    payload = command.args
    if message.from_user is None or payload is None:
        return
    if GAME_TARGETS[payload] == "love":
        # Clear the previous welcome marker before setting a consent destination.
        await state.clear()
        await PersonaReadingHandlers(LOVE_ORACLE_FLOW).start_from_command(
            message, state, onboarding, privacy_retention_days
        )
    else:
        await HoroscopeHandlers().start_from_command(
            message, state, onboarding, birth_profile_service, privacy_retention_days
        )
    await track_game_entry(onboarding, message.from_user.id, numa_product_analytics, payload)
