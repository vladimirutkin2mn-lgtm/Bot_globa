"""Verify picker exits through the real router order with synthetic Telegram screens."""

import asyncio
import subprocess
import sys
from datetime import date
from unittest.mock import AsyncMock, patch

from aiogram import Bot
from aiogram.types import InlineKeyboardMarkup, Message

from app.bot import texts
from app.bot.main import close_dispatcher, create_dispatcher
from app.bot.states import PaymentStates, TarotStates
from app.config import Settings
from app.domain.daily_horoscope import DailyHoroscopeMode
from app.domain.natal_chart import ZodiacSign
from app.services.daily_sky import build_daily_horoscope
from tests.test_daily_horoscope_handlers import FakeOnboarding, FakePreferences, _callback, _state


def test_picker_returns_to_its_source() -> None:
    # The dispatcher registers singleton routers that can only have one parent.
    subprocess.run([sys.executable, "-m", __name__], check=True, timeout=90)


async def _run() -> None:
    settings = Settings()
    dp = create_dispatcher(settings)
    bot = Bot(settings.telegram_bot_token.get_secret_value())
    state = _state(bot)
    prefs = FakePreferences(DailyHoroscopeMode.DISABLED)
    snapshots = AsyncMock()
    snapshots.get_or_create.return_value = build_daily_horoscope(date(2026, 12, 31))
    screen = AsyncMock()
    markup: InlineKeyboardMarkup | None = None

    async def click(data: str, *, stale: bool = False) -> str:
        nonlocal markup
        event = _callback(bot, data)
        assert isinstance(event.message, Message)
        event = event.model_copy(
            update={"message": event.message.model_copy(update={"reply_markup": markup})}
        )
        screen.reset_mock()
        await dp.propagate_event(
            "callback_query",
            event,
            bot=bot,
            state=state,
            raw_state=await state.get_state(),
            onboarding=FakeOnboarding(),
            daily_horoscopes=prefs,
            daily_snapshots=snapshots,
        )
        if stale:
            screen.assert_not_awaited()
            return ""
        screen.assert_awaited_once()
        assert screen.await_args
        markup = screen.await_args.kwargs["reply_markup"]
        return str(screen.await_args.args[2])

    def button(label: str) -> str:
        assert markup
        matches = [
            b.callback_data for row in markup.inline_keyboard for b in row if label in b.text
        ]
        assert len(matches) == 1 and matches[0], (label, matches)
        return matches[0]

    try:
        with (
            patch("app.bot.rate_limit.FixedWindowRateLimiter.allow", return_value=True),
            patch.object(bot.session, "make_request", AsyncMock(return_value=True)),
            patch("app.bot.daily_entry_handlers.show_screen", screen),
            patch("app.bot.core_handlers.show_screen", screen),
            patch("app.bot.home_question.show_screen", screen),
            patch("app.bot.daily_snapshot_handlers.send_artifact", screen),
        ):
            assert "Какой у вас знак" in await click("menu:daily")
            picker = markup
            for pending in (
                TarotStates.waiting_for_context,
                PaymentStates.waiting_for_receipt_contact,
            ):
                await state.set_state(pending)
                await state.set_data({"draft": "synthetic"})
                for back in ("menu:daily", "menu:home", "daily:all"):
                    await click(back, stale=True)
                    assert await state.get_state() == pending.state
                    assert await state.get_data() == {"draft": "synthetic"}
                await state.clear()
            for _ in range(2):
                markup = picker
                # The pre-fix button used the same callback as the home entry.
                assert await click("menu:daily") == texts.MAIN_MENU
            snapshots.get_or_create.assert_not_awaited()
            await click("menu:daily")
            assert await click(button("В меню")) == texts.MAIN_MENU
            for sign in (None, ZodiacSign.ARIES):
                prefs.zodiac_sign = sign
                first = await click("menu:daily")
                if sign is not None:
                    assert "Овен" in first and "Рыбы" not in first
                    await click(button("Ещё"))
                    await click(button("Сменить"))
                    assert await click(button("Назад")) == first
                    await click(button("Ещё"))
                digest = await click(button("Все знаки"))
                assert "Овен" in digest and "Рыбы" in digest
                await click(button("Ещё"))
                await click(button("Выбрать" if sign is None else "Сменить"))
                assert await click(button("Назад")) == digest
                assert prefs.zodiac_sign is sign
            assert not prefs.configured and not prefs.signs and not prefs.differences
            assert prefs.mode == DailyHoroscopeMode.DISABLED
            assert snapshots.get_or_create.await_count == 6
    finally:
        await close_dispatcher(dp)
        await bot.session.close()


if __name__ == "__main__":
    asyncio.run(_run())
