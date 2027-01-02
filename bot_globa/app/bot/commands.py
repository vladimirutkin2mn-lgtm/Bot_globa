"""The commands Telegram itself offers, and the deep links that skip the menu.

Two pieces of chrome the bot owns rather than draws. `set_my_commands` is what makes the
blue Menu button in the Telegram composer useful instead of empty, and a `?start=` payload
lets an ad or a shared link land on the scenario it promised rather than on a menu the
reader then has to re-navigate.

A payload is a scenario code and nothing else. It arrives from outside, so it selects a
handler by exact match against a router's own namespace and is never interpolated,
executed or stored.
"""

import logging

from aiogram import Bot
from aiogram.exceptions import TelegramAPIError
from aiogram.types import BotCommand, BotCommandScopeAllGroupChats, MenuButtonCommands

from app.bot import group_handlers
from app.bot.group_compatibility_handlers import install_group_compatibility_mechanics
from app.bot.group_compatibility_ux import install_group_compatibility_ux
from app.bot.group_daily_cleanup import install_group_daily_cleanup
from app.bot.group_p1_08 import install_group_p1_08
from app.bot.group_social_handlers import install_group_social_mechanics
from app.bot.group_viral_handlers import install_group_viral_mechanics
from app.bot.group_viral_upgrade import install_group_viral_upgrade
from app.bot.payment_status_handlers import install_payment_status_handlers

logger = logging.getLogger(__name__)

BOT_COMMANDS: tuple[BotCommand, ...] = (
    BotCommand(command="start", description="🔮 Начать заново"),
    BotCommand(command="love", description="💞 Любовный оракул"),
    BotCommand(command="tarot", description="🔮 Таролог"),
    BotCommand(command="psy", description="🌙 Внутренний разбор"),
    BotCommand(command="astro", description="🪐 Астролог"),
    BotCommand(command="pay", description="💳 Оплата"),
    BotCommand(command="paysupport", description="💬 Помощь с оплатой"),
    BotCommand(command="terms", description="📄 Условия оплаты"),
)

_STORY_COMMANDS = (
    BotCommand(command="pastlife", description="🕰 Прошлая жизнь чата"),
    BotCommand(command="deck", description="🃏 Колода чата"),
)

# Complete supported command registry. Secondary games remain valid when typed explicitly
# and stay aligned with /grouphelp even though Telegram's visible menu is intentionally smaller.
GROUP_COMMANDS: tuple[BotCommand, ...] = (
    *_STORY_COMMANDS,
    BotCommand(command="card", description="🔮 Карта дня для всего чата"),
    BotCommand(
        command="compatibility",
        description="💞 Совместимость участников",
        is_ephemeral=True,
    ),
    BotCommand(command="couple", description="💘 Кармическая пара дня"),
    BotCommand(command="duel", description="⚔️ Битва знаков"),
    BotCommand(command="seance", description="🕯 Спиритический сеанс"),
    BotCommand(command="taro", description="🎱 Таро Да/Нет"),
    BotCommand(command="advice", description="🪐 Космическая погода"),
    BotCommand(command="party", description="🎉 Игры для компании"),
    BotCommand(command="event", description="🃏 Расклад на событие"),
    BotCommand(command="grouphelp", description="✨ Игры Numa для группы"),
)

# Match the primary group buttons, with one route to the rest of the catalogue.
VISIBLE_GROUP_COMMANDS: tuple[BotCommand, ...] = (
    *_STORY_COMMANDS,
    BotCommand(command="compatibility", description="💞 Совместимость", is_ephemeral=True),
    BotCommand(command="duel", description="⚔️ Астро-дуэль"),
    BotCommand(command="grouphelp", description="✨ Другие игры"),
)

install_payment_status_handlers()
install_group_social_mechanics()
install_group_compatibility_mechanics()
install_group_compatibility_ux()
install_group_viral_mechanics()
install_group_viral_upgrade()
install_group_p1_08()
group_handlers.GROUP_HELP = group_handlers.GROUP_HELP.replace(
    "💞 /compatibility — совместимость участников",
    "💞 /compatibility — совместимость по знакам или натальной карте",
)
install_group_daily_cleanup()


async def configure_commands(bot: Bot) -> None:
    """Publish private defaults plus the compact group discovery surface."""
    try:
        await bot.set_my_commands(list(BOT_COMMANDS))
        await bot.set_my_commands(
            list(VISIBLE_GROUP_COMMANDS),
            scope=BotCommandScopeAllGroupChats(),
        )
        await bot.set_chat_menu_button(menu_button=MenuButtonCommands())
    except TelegramAPIError:
        logger.warning("bot_commands_not_published")
